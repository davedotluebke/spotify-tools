"""
Web endpoint behind the "Add this song instead" links (AWS Lambda function URL).

GET shows a confirmation page and changes nothing, because mail scanners and link
previews open links on their own. Pressing the button POSTs the same token, which
puts the request on a queue. The cron server picks it up from there and changes the
playlist, so this endpoint never holds Spotify credentials and the server needs no
open port.
"""
import base64
import datetime
import html
import json
import os
import urllib.parse

import boto3

from replace_links import InvalidToken, read_token

_secret = None


def get_secret():
    global _secret
    if _secret is None:
        _secret = boto3.client("ssm").get_parameter(
            Name=os.environ["SECRET_PARAMETER"], WithDecryption=True)["Parameter"]["Value"]
    return _secret


def enqueue(request):
    boto3.client("sqs").send_message(
        QueueUrl=os.environ["QUEUE_URL"], MessageBody=json.dumps(request))


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Song of the Day</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  max-width: 26rem; margin: 15vh auto 0; padding: 0 1.5rem; }}
h1 {{ font-size: 1.35rem; line-height: 1.3; }}
button {{ font: inherit; font-weight: 600; color: #fff; background: #15803d; border: 0;
  border-radius: 999px; padding: .75rem 1.75rem; min-height: 48px; cursor: pointer; }}
</style></head><body>{body}</body></html>"""


def page(status, body):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex",
            "Content-Security-Policy":
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'none'",
        },
        "body": PAGE.format(body=body),
    }


def handler(event, context):
    method = event["requestContext"]["http"]["method"]
    if method == "GET":
        token = (event.get("queryStringParameters") or {}).get("t", "")
    elif method == "POST":
        body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8", "replace")
        token = urllib.parse.parse_qs(body).get("t", [""])[0]
    else:
        return page(405, "<h1>That isn't supported here.</h1>")

    try:
        request = read_token(token, get_secret())
    except InvalidToken as e:
        if str(e) == "expired":
            return page(410, "<h1>This link has expired.</h1>"
                             "<p>Links work for 7 days after the email. "
                             "You can still change the playlist in Spotify.</p>")
        return page(400, "<h1>This link isn't valid.</h1>"
                         "<p>Try opening it again from the email.</p>")

    song = "<strong>{}</strong> by {}".format(
        html.escape(request["track_name"]), html.escape(request["artist"]))

    if method == "GET":
        day = datetime.date.fromisoformat(request["date"])
        warning = ("<p>This song is already on the playlist, so it will be there twice.</p>"
                   if request["already_on_playlist"] else "")
        return page(200,
                    "<h1>Add this song instead?</h1>"
                    "<p>{} will replace the song chosen for {}.</p>{}"
                    "<form method=\"post\" action=\"?\">"
                    "<input type=\"hidden\" name=\"t\" value=\"{}\">"
                    "<button type=\"submit\">Replace</button></form>".format(
                        song, day.strftime("%A, %B %d"), warning, html.escape(token)))

    enqueue(request)
    return page(200, "<h1>On its way</h1><p>{} should be on the playlist in a minute "
                     "or two. Tomorrow's email will confirm it.</p>".format(song))
