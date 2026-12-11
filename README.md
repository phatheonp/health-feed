# Health Feed for TV Displays

Merges several health news sources into **one clean RSS feed** that smart-TV and
digital-signage apps can show as a slideshow or news ticker.

Each item is reworked for a big screen:

- the headline is trimmed to about 90 characters
- the summary is plain text with no HTML, capped at 220 characters
- every item has one image where possible, written as `<enclosure>`, `<media:content>` and `<media:thumbnail>` so that whichever tag your display app reads, it finds it
- duplicates (same link or same headline) and stories older than 14 days are dropped
- no single source can fill the screen (at most 8 items each)

Output:

| File | Use |
|---|---|
| `public/feed.xml` | RSS 2.0. Give this URL to your TV app. |
| `public/feed.json` | JSON Feed 1.1, for apps or custom players that prefer JSON |

## Default sources

| Source | Notes |
|---|---|
| NPR Health | Good photos |
| ScienceDaily (Health & Medicine) | Research news, usually no images: add a `fallback_image` |
| KFF Health News | Health policy; the audio "Minute" items are filtered out |
| NIH News Releases | Uses a non-standard date format, which the script handles |
| Harvard Health Publishing | Consumer health tips |
| WHO | **Off by default.** The feed currently serves old 2020 stories with wrong dates |

Add, remove or pause sources in `feeds.yaml`.

## Run it locally

```bash
pip install -r requirements.txt
python aggregator.py            # writes public/feed.xml and public/feed.json
```

## Host it free with a URL that updates itself (GitHub Pages)

1. Create a GitHub repository and push this folder to it.
2. In the repository, go to **Settings → Pages → Source** and choose **GitHub Actions**.
3. Open the **Actions** tab and run **Build health feed** once. After that it runs every 30 minutes.
4. Your feed is at `https://<your-user>.github.io/<repo>/feed.xml`. Put that URL in
   `feeds.yaml` under `output.link`, then enter it in your TV app.

Any always-on machine works too: run `python aggregator.py --out /var/www/html` from cron every 30 minutes.

## Plugging into a TV app

Most signage apps (for example Yodeck, ScreenCloud, OptiSigns, Rise Vision, and the RSS widgets in
Samsung MagicINFO and LG SuperSign) have an **RSS** or **News feed** app or widget. Paste in the
`feed.xml` URL. If the app shows titles but no pictures, check its settings for an option like
"show media" or "use enclosure image". The feed provides all three image tags.

## Tuning for a waiting room or lobby

- `exclude_keywords`: keep topics you don't want on a public screen out of the feed
- `require_image: true`: show only stories that have a picture
- `fallback_image` on a source: a logo or stock photo used when a story has none
- `max_age_days`: lower it for a fresher screen

## Notes

- If one source goes down, its last good stories (kept in `.cache/`) stay in the feed. If every
  source fails, the existing feed is left unchanged rather than replaced with an empty one.
- Headlines, summaries and images belong to the original publishers. Linking to their RSS output is
  standard use. For a commercial or public display, check each source's terms. NIH content is US
  government work and generally public domain.
