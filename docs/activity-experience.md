# Publish a configurable activity

Upload the activity headline art and images to the managed public resource library. Use the returned URLs with their content hashes so a replaced image has its own cache entry.

Save a schema-1 JSON file with `presentation`, `sections`, and `actions`. The artwork in `presentation` is shared by the directory, chat card and activity page. Text and rules support Chinese and English, with a fallback to the supplied text.

```json
{
  "schema": 1,
  "presentation": { "palette": "sage", "artwork_url": "/activity/example/cover.webp", "title_art_url": "/activity/example/title.webp" },
  "sections": [
    { "kind": "text", "body": "在广场分享一次近况。", "body_en": "Share an update in Square." },
    { "kind": "progress", "metric": "personal", "title": "任务进度", "title_en": "Your progress" },
    { "kind": "rules", "body": "活动期间发布的发言计入进度。", "body_en": "Posts published during this activity count toward your progress." }
  ],
  "actions": ["publish", "claim_personal"]
}
```

Create a campaign that space administrators can claim using `python manage.py configure_activity_experience <key> page.json --create --title '<title>' --days 14 --personal-target 1 --personal-reward 'bubble:<reward-id>:<resource-key>'`. The reward must already be supported by the client. When using assets uploaded separately from the Web App, replace the illustrative relative URLs with managed resource URLs.

Update the page for the same campaign using `python manage.py configure_activity_experience <key> page.json`. The server derives a new revision from the changed page and artwork. An update preserves the campaign key, time window, participation and rewards. The new revision loads when the user next opens the activity.

Sections support `text`, `image` with a `url`, `progress` with `personal` or `space`, and `rules`. Available actions are `publish`, `claim_points`, `contribute`, `claim_personal`, and `claim_space`. Actions use the existing authenticated activity endpoints and their eligibility rules. New interactions outside this contract require an implementation and release of the relevant client or server module.
