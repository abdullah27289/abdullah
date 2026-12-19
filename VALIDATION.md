# Release 1.2 validation

- 19 local tests passed on Python 3.9.6.
- Coverage includes HTTP webhooks, supported URL validation, owner-only mode, public non-owner access, isolated delivery to different users, duplicate requests, per-user hourly limits, one pending download per user, text flood limits, temporary-file cleanup, and private status endpoints.
- The advertising test uses a local mock URL and confirms this order: advertise to the requesting user, wait five seconds, then deliver that user's file. No real advertising impressions or clicks were generated.
- Ads remain disabled until the publisher sets AD_SMARTLINK. The app does not open ad links automatically.
- The previous release was deployed on Render Free and passed live Telegram /start and TikTok download/delivery checks.
- YouTube, Instagram and X URL formats are tested locally; those services have not yet been checked with live links.
- Runtime credentials and user directories are not exposed in the source repository or public endpoints.
