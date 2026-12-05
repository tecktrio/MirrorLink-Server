# Direct S3 HLS playback

The Virtual Screen and standalone viewer play the server's HLS broadcast. Both show status when a stream is preparing or unavailable. Use a browser with native HLS or Media Source Extensions with H.264 support.

Timeline changes are drafts until **Update Screen** is clicked. The worker prepares all items in the saved schedules and records an item count for the dashboard popup. The previous stream continues during preparation and switches at a clip boundary after a successful update. A failed update keeps the previous published playlist. When upgrading a screen that is already broadcasting, its saved timeline is adopted once as the initial published timeline. Existing videos play in full unless a trim has been set explicitly.

Published updates prepare aligned 360p, 540p, and 720p H.264/AAC renditions. Existing 540p segments are reused where available. Players choose among the renditions based on connection conditions. Existing published timelines keep their 540p feed until the next successful **Update Screen**, and the adaptive playlist becomes available once the live window contains all three renditions.

## Deploy

1. Install FFmpeg with libx264, AAC, and FFprobe on the worker host. The worker needs access to the configured S3 bucket and to the server's `Contents/` directory for legacy uploads held on disk.
2. Give the worker S3 read access to original media and read, write, and delete access to the `hls/` prefix. Allow GET and HEAD from the deployed viewer and web app origins in S3 CORS. Keep HLS objects private. The worker signs the playlist and segments.
3. Run `python manage.py run_live_hls` as a supervised service. It discovers registered screens by default. An optional space-separated `MIRRORLINK_HLS_SCREENS` value in the worker environment restricts processing to those screens, which is useful in local testing. The API serves HLS status for all registered screens.
4. Verify the existing schedules are ready before rolling out the updated API, web app, and viewer to customer devices. Restart previously running viewers so they load the new player. The old slide-event API returns HTTP 410.
5. Verify live playback, an update to a timeline, pause and resume, a schedule boundary, and reconnect on the oldest TVs you support. If you must roll the release back, restore the prior API, web app, and viewer versions together.

The worker stores reusable media in `hls/assets/` and a manifest in `hls/channels/<screen-id>/<generation>.m3u8`. A lifecycle rule can expire abandoned channel objects after a day. Keep prepared assets and their cache indexes outside that rule.

## Resumable media uploads

The media upload page sends original files up to 5,000 MiB directly to S3 in 16 MiB parts. Django authenticates each control request, signs the individual parts, and creates the library record once S3 has assembled the object. Nginx and Django handle only the small control requests for this flow. **Update Screen** still prepares HLS after publication is requested.

Deploy the updated backend and web app together and restart the API service. Serve the web app over HTTPS so the browser can compute upload checksums. In the S3 bucket CORS configuration, allow `PUT` and the `x-amz-checksum-sha256` header from the web app origin while retaining the existing playback rules. The configured AWS principal needs multipart create, upload, list, complete, and abort access to `contents/` as well as access to inspect completed objects. An S3 lifecycle rule can abort abandoned multipart uploads after the desired resume window.

After a page refresh, resume in the same browser by selecting the original file and using the same title, description, and screen. The browser uses the existing session and sends only the parts S3 hasn't already stored.
