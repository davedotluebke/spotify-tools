# Replace links

The nightly email has an "Add this song instead" icon next to most songs. This directory holds the small web endpoint those icons open.

1. The icon opens a signed link on an AWS Lambda function URL. That shows a page with a **Replace** button and changes nothing, because mail scanners open links on their own.
2. Pressing the button puts the request on an SQS queue.
3. On the cron server, `song_of_the_day.py --process-replacements` runs every minute, takes requests off the queue and swaps the song in the playlist.
4. The next nightly email says what was replaced and highlights the new song.

The endpoint has no Spotify access, and the server needs no open port. Links are signed for one song, one day and one profile, and stop working after 7 days. Anyone who has a link can use it, so forwarding the email shares that ability. Until the link expires, a different song from the same email can be chosen instead.

## Setup

Needs the AWS CLI with permission to manage CloudFormation, Lambda, SQS, IAM and SSM parameters. At this volume it should stay within the AWS free tier.

```bash
python3 replace_service/deploy.py --server-role SERVER_IAM_ROLE --aws-profile PROFILE
```

Then on the server:

1. Copy the `replace-links.json` it wrote to `~/.spotify-tools/`.
2. `pip install --user boto3`
3. Add one cron line. It covers all profiles:

   ```
   * * * * * /usr/bin/python3 /path/to/song_of_the_day.py --process-replacements -q >> ~/logs/replacements.log 2>&1
   ```

Without `replace-links.json`, the email goes out without icons. To leave them out for one profile, set `"replace_links": false` in its `config.json`.

Run `deploy.py` again after changing `handler.py` or `replace_links.py`.

## Removal

Delete the `song-of-the-day-links` CloudFormation stack and the `/song-of-the-day/replace-link-secret` SSM parameter, then remove the cron line and `replace-links.json`.
