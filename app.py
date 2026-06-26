import os
import json
import requests
from datetime import datetime
from requests_oauthlib import OAuth1Session
from collections import defaultdict
import redis
from openai import OpenAI
import ssl
import time

# URL of the consolidated list
CONSOLIDATED_LIST_URL = "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.json"

# Redis setup
redis_url = os.getenv('REDIS_URL', 'redis://localhost:6379')

# Create SSL context that doesn't verify certificates (for Heroku Redis)
ssl_context = ssl.create_default_context()
ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE

redis_client = redis.from_url(
    redis_url,
    ssl_cert_reqs=None,
    ssl_ca_certs=None,
    ssl_check_hostname=False
)

# Twitter API credentials
CONSUMER_KEY = os.environ.get("CONSUMER_KEY")
CONSUMER_SECRET = os.environ.get("CONSUMER_SECRET")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN")
ACCESS_TOKEN_SECRET = os.environ.get("ACCESS_TOKEN_SECRET")

# OpenAI API configuration
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.5")
OPENAI_SEARCH_CONTEXT_SIZE = os.environ.get("OPENAI_SEARCH_CONTEXT_SIZE", "medium")

# Production safeguards
MAX_FOLLOW_UPS_PER_RUN = 5  # Prevent spam if batch sanctions drop
RATE_LIMIT_DELAY = 2  # Seconds between tweets to avoid rate limits

def test_redis_connection():
    try:
        redis_client.ping()
        print("Successfully connected to Redis!")
    except Exception as e:
        print(f"Redis connection error: {e}")

def get_current_list():
    response = requests.get(CONSOLIDATED_LIST_URL)
    full_data = response.json()
    # Extract only sources and names
    simplified_data = [{'source': item['source'], 'name': item['name']} for item in full_data['results']]
    return simplified_data

def load_previous_state():
    state = redis_client.get('previous_state')
    if state:
        return json.loads(state)
    return None

def save_current_state(current_state):
    redis_client.set('previous_state', json.dumps(current_state))

def compare_lists(previous, current):
    previous_items = {item['name']: item['source'] for item in previous}
    current_items = {item['name']: item['source'] for item in current}
    
    added = defaultdict(list)
    removed = defaultdict(list)
    
    for name, source in current_items.items():
        if name not in previous_items:
            added[source].append(name)
    
    for name, source in previous_items.items():
        if name not in current_items:
            removed[source].append(name)
    
    return added, removed

def send_tweet(message, in_reply_to_id=None):
    payload = {"text": message}
    if in_reply_to_id:
        payload["reply"] = {"in_reply_to_tweet_id": in_reply_to_id}
    
    oauth = OAuth1Session(
        CONSUMER_KEY,
        client_secret=CONSUMER_SECRET,
        resource_owner_key=ACCESS_TOKEN,
        resource_owner_secret=ACCESS_TOKEN_SECRET,
    )
    
    response = oauth.post(
        "https://api.twitter.com/2/tweets",
        json=payload,
    )
    
    if response.status_code != 201:
        raise Exception(
            f"Request returned an error: {response.status_code} {response.text}"
        )
    
    print(f"Tweet sent successfully: {message}")
    json_response = response.json()
    return json_response['data']['id']

def get_openai_client():
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not set")
    return OpenAI(api_key=OPENAI_API_KEY)

def extract_openai_text(response):
    output_text = getattr(response, "output_text", None)
    if output_text:
        return output_text.strip()

    text_parts = []
    for output in getattr(response, "output", []) or []:
        for content in getattr(output, "content", []) or []:
            text = getattr(content, "text", None)
            if text:
                text_parts.append(text)
    return " ".join(text_parts).strip()

def append_source_url(tweet, source_url):
    if not source_url or source_url in tweet:
        return tweet
    return f"{tweet} Source: {source_url}"

def parse_context_payload(raw_text):
    raw_text = raw_text.strip()
    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        raw_text = "\n".join(lines).strip()

    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start != -1 and end != -1 and start < end:
        raw_text = raw_text[start:end + 1]

    payload = json.loads(raw_text)
    importance = str(payload.get("importance", "")).strip().lower()
    tweet = str(payload.get("tweet", "")).strip()
    if not tweet:
        return None
    if importance in {"unimportant", "trivial", "skip", "no_context", "insufficient"}:
        return None

    source_url = str(payload.get("source_url", "")).strip()
    tweet = append_source_url(tweet, source_url)
    return tweet

def get_sanctions_context_with_openai(name, source):
    """
    Uses OpenAI web search to decide whether an added sanctions party needs context.
    Returns a drafted follow-up tweet for important parties, otherwise None.
    """
    try:
        client = get_openai_client()
        
        input_messages = [
            {
                "role": "system",
                "content": """You are a sanctions research editor for @OFAC_Tracker.
Use web search and official sources to decide whether a newly added sanctions party is important enough to deserve a context reply.

Include context by default whenever official-source context can explain who the party is, where it is based, what network/program it is tied to, or why the designation matters.
Classify as unimportant only when the party is truly low-value for readers: no meaningful public context beyond the listing, a minor alias/duplicate, or an obscure party where official sources do not explain significance.

Return JSON only with keys:
importance: "include" or "unimportant"
reason: one short internal reason for the classification
tweet: if context exists, factual follow-up text; use up to 560 characters when the context needs more than one tweet, otherwise keep it concise
source_url: one official source URL used for the tweet, or empty string

The tweet must start with the party name, avoid hype, avoid markdown, and include why the party matters. Do not invent facts. If official information is insufficient or genuinely unimportant, classify as unimportant."""
            },
            {
                "role": "user",
                "content": f"Research '{name}' newly added on the {source} list, classify importance, and draft the context tweet if warranted."
            }
        ]
        
        response = client.responses.create(
            model=OPENAI_MODEL,
            input=input_messages,
            tools=[
                {
                    "type": "web_search",
                    "search_context_size": OPENAI_SEARCH_CONTEXT_SIZE,
                    "filters": {
                        "allowed_domains": [
                            "treasury.gov",
                            "home.treasury.gov",
                            "ofac.treasury.gov",
                            "bis.doc.gov",
                            "state.gov",
                            "federalregister.gov",
                            "trade.gov"
                        ]
                    }
                }
            ],
            tool_choice="required",
            text={"format": {"type": "json_object"}}
        )
        
        content = parse_context_payload(extract_openai_text(response))
        if not content:
            print(f"OpenAI classified '{name}' as unimportant or found insufficient official context; skipping follow-up")
            return None

        print(f"Generated context for '{name}': {content}")
        return content
        
    except Exception as e:
        print(f"Error getting context from OpenAI for '{name}': {e}")
        return None

def format_changes(changes, action):
    messages = []
    for source, names in changes.items():
        if len(names) == 1:
            messages.append(f"{source} {action}: {names[0]}")
        else:
            names_str = ", and ".join(names)
            messages.append(f"{source} {action}: {names_str}")
    return messages

def split_message(message, max_length=280):
    words = message.split()
    chunks = []
    current_chunk = ""

    for word in words:
        if len(word) > max_length:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = ""
            if word.startswith(("http://", "https://")):
                chunks.append(word)
            else:
                chunks.extend(word[i:i + max_length] for i in range(0, len(word), max_length))
        elif not current_chunk:
            current_chunk = word
        elif len(f"{current_chunk} {word}") <= max_length:
            current_chunk = f"{current_chunk} {word}"
        else:
            chunks.append(current_chunk)
            current_chunk = word

    if current_chunk:
        chunks.append(current_chunk)

    return chunks

def send_tweet_thread(message, in_reply_to_id):
    previous_tweet_id = in_reply_to_id
    sent_tweet_ids = []

    for chunk in split_message(message):
        previous_tweet_id = send_tweet(chunk, in_reply_to_id=previous_tweet_id)
        sent_tweet_ids.append(previous_tweet_id)

    return sent_tweet_ids

def check_for_updates():
    print(f"Checking for updates at {datetime.now()}")
    
    current_list = get_current_list()
    previous_list = load_previous_state()
    
    if previous_list is None:
        save_current_state(current_list)
        print("Initial state saved. No comparison made.")
        return
    
    added, removed = compare_lists(previous_list, current_list)
    
    # Count total added entities
    total_added = sum(len(names) for names in added.values())
    
    if added or removed:
        messages = format_changes(added, "added")
        messages.extend(format_changes(removed, "removed"))
        
        full_message = " | ".join(messages)
        message_chunks = split_message(full_message)
        
        # Collect all tweet IDs for follow-ups (keyed by entity name)
        main_tweet_ids = {}
        
        try:
            # Post to Twitter - main thread
            previous_tweet_id = None
            for i, chunk in enumerate(message_chunks):
                if i == 0:
                    tweet_id = send_tweet(chunk)
                    # Store the first tweet ID for each added entity for follow-ups
                    for source, names in added.items():
                        for name in names:
                            main_tweet_ids[name] = tweet_id
                else:
                    tweet_id = send_tweet(chunk, in_reply_to_id=previous_tweet_id)
                previous_tweet_id = tweet_id
            
            # Generate and send follow-up tweets for ADDED entities with safeguards
            follow_up_count = 0
            skipped_count = 0
            
            for source, names in added.items():
                for name in names:
                    # Check if we've hit the max follow-ups limit
                    if follow_up_count >= MAX_FOLLOW_UPS_PER_RUN:
                        skipped_count += 1
                        continue
                    
                    # Get context from OpenAI for important additions
                    context = get_sanctions_context_with_openai(name, source)
                    
                    if context:
                        # Send follow-up context as a reply thread when it exceeds one tweet
                        try:
                            followup_ids = send_tweet_thread(context, main_tweet_ids.get(name, previous_tweet_id))
                            print(f"Sent {len(followup_ids)} follow-up tweet(s) for {name}")
                            follow_up_count += 1
                            
                            # Rate limit protection - sleep between tweets
                            if follow_up_count < MAX_FOLLOW_UPS_PER_RUN:
                                time.sleep(RATE_LIMIT_DELAY)
                                
                        except Exception as e:
                            print(f"Error sending follow-up tweet for {name}: {e}")
                    else:
                        print(f"No follow-up tweet sent for {name} (no verified information found)")
            
            # Report if any were skipped due to limit
            if skipped_count > 0:
                print(f"Skipped {skipped_count} entities due to MAX_FOLLOW_UPS_PER_RUN limit ({MAX_FOLLOW_UPS_PER_RUN})")
            
        except Exception as e:
            print(f"Error posting messages: {str(e)}")
        
        save_current_state(current_list)
    else:
        print("No changes detected.")

if __name__ == "__main__":
    check_for_updates()
