import os
import json
import requests
from datetime import datetime
from requests_oauthlib import OAuth1Session
from collections import defaultdict
import redis
from openai import OpenAI
import argparse
import logging
import time

# URL of the consolidated list
CONSOLIDATED_LIST_URL = "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.json"

# Redis setup
redis_url = os.getenv('REDIS_URL', 'redis://localhost:6379')

# Heroku Key-Value Store uses self-signed certificates.
tls = dict(ssl_cert_reqs=None, ssl_check_hostname=False) if redis_url.startswith("rediss://") else {}
redis_client = redis.from_url(redis_url, socket_timeout=15, socket_connect_timeout=10, **tls)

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

def get_current_list():
    response = requests.get(CONSOLIDATED_LIST_URL, timeout=(10, 90))
    response.raise_for_status()
    data = response.json()
    rows = data["results"]
    if not rows or len(rows) != data["total"] or data.get("offset", 0):
        raise ValueError("Empty or incomplete CSL response")
    return [{"source": row["source"], "name": row["name"]} for row in rows]


def load_previous_state():
    state = redis_client.get('previous_state')
    if state:
        return json.loads(state)
    return None

def save_current_state(current_state):
    redis_client.set('previous_state', json.dumps(current_state))

def compare_lists(previous, current):
    def entries(rows):
        return dict.fromkeys((row["source"], row["name"].strip())
                             for row in rows if row["name"].strip())

    previous_items = entries(previous)
    current_items = entries(current)
    added = defaultdict(list)
    removed = defaultdict(list)
    for source, name in current_items:
        if (source, name) not in previous_items:
            added[source].append(name)
    for source, name in previous_items:
        if (source, name) not in current_items:
            removed[source].append(name)
    return added, removed


def x_session():
    return OAuth1Session(
        CONSUMER_KEY,
        client_secret=CONSUMER_SECRET,
        resource_owner_key=ACCESS_TOKEN,
        resource_owner_secret=ACCESS_TOKEN_SECRET,
    )


def send_tweet(message, in_reply_to_id=None):
    payload = {"text": message}
    if in_reply_to_id:
        payload["reply"] = {"in_reply_to_tweet_id": in_reply_to_id}
    
    oauth = x_session()
    response = oauth.post(
        "https://api.x.com/2/tweets",
        json=payload, timeout=(10, 30), allow_redirects=False,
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

PENDING = "ofactivity:pending"


def check_for_updates(store=None):
    print(f"Checking for updates at {datetime.now()}")
    pending = store.get(PENDING) if store is not None else None
    if pending:
        batch = json.loads(pending)
    else:
        current = get_current_list()
        previous = load_previous_state()
        if previous is None:
            save_current_state(current)
            print("Initial state saved without posting")
            return
        if len(current) < 0.9 * len(previous):
            raise ValueError("CSL shrank by over 10%, refusing possible false removals")
        added, removed = compare_lists(previous, current)
        if not added and not removed:
            print("No changes detected")
            return

        messages = format_changes(added, "added") + format_changes(removed, "removed")
        chunks = split_message(" | ".join(messages))
        if len(chunks) > 5:
            additions = sum(map(len, added.values()))
            removals = sum(map(len, removed.values()))
            chunks = [
                f"US Consolidated Screening List changes since the last snapshot: "
                f"{additions} additions, {removals} removals across "
                f"{len(set(added) | set(removed))} lists. "
                "https://www.trade.gov/consolidated-screening-list"
            ]
            added = {}
        batch = dict(current=current, chunks=chunks, added=added, ids=[])
        if store is not None:
            store.set(PENDING, json.dumps(batch))

    ids = batch["ids"]
    for chunk in batch["chunks"][len(ids):]:
        tweet_id = send_tweet(chunk, in_reply_to_id=ids[-1]) if ids else send_tweet(chunk)
        ids.append(tweet_id)
        if store is not None:
            store.set(PENDING, json.dumps(batch))

    # A failed primary post must never advance the baseline. Optional context
    # runs after the checkpoint so it cannot cause a replay of the main alert.
    save_current_state(batch["current"])
    if store is not None:
        store.delete(PENDING)

    attempts = 0
    for source, names in batch["added"].items():
        for name in names:
            if attempts >= MAX_FOLLOW_UPS_PER_RUN:
                return
            attempts += 1
            context = get_sanctions_context_with_openai(name, source)
            if context:
                try:
                    send_tweet_thread(context, ids[0])
                    time.sleep(RATE_LIMIT_DELAY)
                except Exception:
                    logging.exception("Optional context post failed")


def run_once():
    lock = redis_client.lock("ofactivity:lock", timeout=900, blocking=False)
    if not lock.acquire():
        print("Another check is active")
        return
    try:
        check_for_updates(redis_client)
    finally:
        lock.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    if parser.parse_args().worker:
        while True:
            try:
                run_once()
            except Exception:
                logging.exception("Check failed, retrying in 10 minutes")
                time.sleep(600)
            else:
                time.sleep(3600)
    else:
        run_once()
