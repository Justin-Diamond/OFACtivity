import os
import json
import requests
from requests_oauthlib import OAuth1Session
from collections import defaultdict
import redis
from openai import OpenAI
import ssl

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

def check_credentials():
    credentials = {
        "CONSUMER_KEY": CONSUMER_KEY,
        "CONSUMER_SECRET": CONSUMER_SECRET,
        "ACCESS_TOKEN": ACCESS_TOKEN,
        "ACCESS_TOKEN_SECRET": ACCESS_TOKEN_SECRET,
        "OPENAI_API_KEY": OPENAI_API_KEY
    }
    
    for key, value in credentials.items():
        if value:
            masked = f"{value[:5]}...{value[-5:]}" if len(value) > 10 else "***"
            print(f"{key}: {masked} (Length: {len(value)})")
        else:
            print(f"{key}: Not set")
    print(f"OPENAI_MODEL: {OPENAI_MODEL}")

def get_current_list():
    response = requests.get(CONSOLIDATED_LIST_URL)
    full_data = response.json()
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

def simulate_send_tweet(message, in_reply_to_id=None, tweet_type="MAIN"):
    """Simulates sending a tweet by printing it instead of actually posting."""
    print(f"\n{'='*60}")
    print(f"[SIMULATED TWEET - {tweet_type}]")
    print(f"{'='*60}")
    if in_reply_to_id:
        print(f"In reply to: {in_reply_to_id}")
    print(f"Content ({len(message)} chars):")
    print(f"\"{message}\"")
    print(f"{'='*60}\n")
    return f"simulated_tweet_id_{hash(message) % 1000000}"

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
    Uses OpenAI web search to classify and draft context.
    For manual test mode: returns a placeholder if OpenAI cannot draft context.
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
            print(f"OpenAI classified '{name}' as unimportant or found insufficient official context; using test placeholder")
            content = f"{name}: Test entity for sanctions tracking. Listed under {source}. Added for testing purposes."
            
        print(f"Generated context for '{name}': {content}")
        return content
        
    except Exception as e:
        print(f"Error getting context from OpenAI for '{name}': {e}")
        placeholder = f"{name}: Test entity for sanctions tracking. Listed under {source}. Added for testing purposes."
        print(f"Using test placeholder: {placeholder}")
        return placeholder

def format_changes(changes, action):
    messages = []
    for source, names in changes.items():
        if len(names) == 1:
            messages.append(f"{source} {action} {names[0]}")
        else:
            names_str = ", ".join(names[:-1]) + f" and {names[-1]}"
            messages.append(f"{source} {action} {names_str}")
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

def simulate_tweet_thread(message, in_reply_to_id):
    previous_tweet_id = in_reply_to_id
    sent_tweet_ids = []

    for chunk in split_message(message):
        previous_tweet_id = simulate_send_tweet(chunk, in_reply_to_id=previous_tweet_id, tweet_type="FOLLOW-UP")
        sent_tweet_ids.append(previous_tweet_id)

    return sent_tweet_ids

def simulate_change(data):
    data.append({
        'name': 'SCF Primorye',
        'source': 'OFAC'
    })
    data.append({
        'name': 'Arctic LNG 2',
        'source': 'OFAC'
    })
    return data

def main():
    print("="*60)
    print("OFAC TRACKER TEST MODE - SIMULATED OUTPUT")
    print("No actual tweets will be sent")
    print("="*60)
    
    print("\nChecking API credentials:")
    check_credentials()
    
    try:
        current_list = get_current_list()
        save_current_state(current_list)
        print("\nInitial state saved to Redis")

        modified_list = simulate_change(current_list)
        print("Simulated changes: Added 'SCF Primorye' (OFAC) and 'Arctic LNG 2' (OFAC)")

        previous_list = load_previous_state()
        added, removed = compare_lists(previous_list, modified_list)

        if added or removed:
            messages = format_changes(added, "added")
            messages.extend(format_changes(removed, "removed"))
            
            full_message = " | ".join(messages)
            if len(full_message) > 280:
                full_message = full_message[:277] + "..."
            
            # Simulate main tweet
            main_tweet_id = simulate_send_tweet(full_message, tweet_type="MAIN")
            
            # Generate and simulate follow-up tweets for ALL ADDED entities
            for source, names in added.items():
                for name in names:
                    print(f"\nResearching {name} with OpenAI...")
                    context = get_sanctions_context_with_openai(name, source)
                    
                    # ALWAYS simulate the follow-up thread (context will never be None in tests)
                    simulate_tweet_thread(context, in_reply_to_id=main_tweet_id)
        else:
            print("No changes detected")

        save_current_state(modified_list)
        print("\nUpdated state saved to Redis")
        print("\n" + "="*60)
        print("TEST COMPLETE")
        print("="*60)

    except Exception as e:
        print(f"An error occurred: {str(e)}")

if __name__ == "__main__":
    main()
