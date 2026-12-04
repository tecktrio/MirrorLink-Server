# Direct S3 HLS playback

The Virtual Screen and standalone viewer play the server's HLS broadcast. Both show status when a stream is preparing or unavailable. Use a browser with native HLS or Media Source Extensions with H.264 support.

Timeline changes are drafts until **Update Screen** is clicked. The worker prepares all items in the saved schedules and records an item count for the dashboard popup. The previous stream continues during preparation and switches at a clip boundary after a successful update. A failed update keeps the previous published playlist. When upgrading a screen that is already broadcasting, its saved timeline is adopted once as the initial published timeline. The current profile is 960 × 540 H.264 with AAC and cuts between items. Existing videos play in full unless a trim has been set explicitly.

## Deploy

1. Install FFmpeg with libx264, AAC, and FFprobe on the worker host. The worker needs access to the configured S3 bucket and to the server's `Contents/` directory for legacy uploads held on disk.
2. Give the worker S3 read access to original media and read, write, and delete access to the `hls/` prefix. Allow GET and HEAD from the deployed viewer and web app origins in S3 CORS. Keep HLS objects private. The worker signs the playlist and segments.
3. Run `python manage.py run_live_hls` as a supervised service. It discovers registered screens by default. An optional space-separated `MIRRORLINK_HLS_SCREENS` value in the worker environment restricts processing to those screens, which is useful in local testing. The API serves HLS status for all registered screens.
4. Verify the existing schedules are ready before rolling out the updated API, web app, and viewer to customer devices. Restart previously running viewers so they load the new player. The old slide-event API returns HTTP 410.
5. Verify live playback, an update to a timeline, pause and resume, a schedule boundary, and reconnect on the oldest TVs you support. If you must roll the release back, restore the prior API, web app, and viewer versions together.

The worker stores reusable media in `hls/assets/` and a manifest in `hls/channels/<screen-id>/<generation>.m3u8`. A lifecycle rule can expire abandoned channel objects after a day. Keep prepared assets and their cache indexes outside that rule.
