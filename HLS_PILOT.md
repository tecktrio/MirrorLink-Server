# Direct S3 HLS playback

The Virtual Screen and standalone viewer play the server's HLS broadcast. Both show status when a stream is preparing or unavailable. Use a browser with native HLS or Media Source Extensions with H.264 support.

Timeline changes are drafts until **Update Screen** is clicked. The worker prepares all items in the saved schedules and records an item count for the dashboard popup. The previous stream continues during preparation and switches at a clip boundary after a successful update. A failed update keeps the previous published playlist. When upgrading a screen that is already broadcasting, its saved timeline is adopted once as the initial published timeline. Existing videos play in full unless a trim has been set explicitly.

Published updates prepare aligned H.264/AAC renditions at 25 fps. New updates default to 360p, 540p, 720p, and 1080p. Set `MIRRORLINK_HLS_MAX_QUALITY` in the worker environment to `720p`, `1080p`, `1440p`, or `2160p` to choose the ceiling for future updates. Restart the worker after changing it. Existing published timelines retain their original quality levels until the next successful **Update Screen**, and reusable lower-resolution segments are kept. Players select a rendition based on connection and device capabilities. Higher resolutions use more encoding resources, storage, and delivery bandwidth. Low-resolution sources can be upscaled, with detail limited by the original.

## Deploy

1. Install FFmpeg with libx264, AAC, and FFprobe on the worker host. The worker needs access to the configured S3 bucket and to the server's `Contents/` directory for legacy uploads held on disk.
2. Give the worker S3 read access to original media and read, write, and delete access to the `hls/` prefix. Allow GET and HEAD from the deployed viewer and web app origins in S3 CORS. Keep HLS objects private. The worker signs the playlist and segments.
3. Run `python manage.py run_live_hls` as a supervised service. It discovers registered screens by default. An optional space-separated `MIRRORLINK_HLS_SCREENS` value in the worker environment restricts processing to those screens, which is useful in local testing. The API serves HLS status for all registered screens.
4. Verify the existing schedules are ready before rolling out the updated API, web app, and viewer to customer devices. Restart previously running viewers so they load the new player. The old slide-event API returns HTTP 410.
5. Verify live playback, an update to a timeline, pause and resume, a schedule boundary, and reconnect on the oldest TVs you support. If you must roll the release back, restore the prior API, web app, and viewer versions together.

The worker stores reusable media in `hls/assets/` and a manifest in `hls/channels/<screen-id>/<generation>.m3u8`. A lifecycle rule can expire abandoned channel objects after a day. Keep prepared assets and their cache indexes outside that rule.

If MongoDB majority acknowledgement is delaying playback and one host owns all feeds, `MIRRORLINK_HLS_SINGLE_WORKER=1` uses a local lock for worker ownership and primary acknowledgement for playback status. Published timelines retain the configured write concern. Remove this setting before adding workers on other hosts so they coordinate through MongoDB leases.

## Scaling on one host

The API reuses successful playback status lookups for one second per API process. Viewer reconnect polls are staggered. Playlist freshness and URL expiry are still evaluated on every response.

The HLS worker keeps screen discovery separate from live publishing and schedules available screens in least-recently-processed order. FFmpeg runs in separate child processes. Draft updates and live preparation have independent queues so draft conversions cannot take every preparation slot. Tune `MIRRORLINK_HLS_TICK_WORKERS` (default 8), `MIRRORLINK_HLS_MANIFEST_WORKERS` (12), `MIRRORLINK_HLS_PREPARE_WORKERS` (2), and `MIRRORLINK_HLS_PUBLISH_WORKERS` (1) after measuring CPU, memory, and playlist freshness. Restart the worker to apply new values.

Load-test on a staging instance at 100, 300, and 1,000 active feeds with ten viewers per feed. Test overlapping timeline publishes, viewer startup, and recovery after a worker restart. Record playlist age, API latency, stall rate, memory, and CloudFront traffic before raising live capacity.

## CloudFront segment delivery pilot

1. Create a CloudFront standard distribution with the existing S3 bucket's regional REST endpoint as the origin. Configure Origin Access Control to always sign origin requests and grant `s3:GetObject` only for `hls/assets/*`, scoped to the distribution ARN. Merge that grant into the existing bucket policy and retain S3 Block Public Access.
2. Create a 2048-bit RSA signing key pair, upload the public key to CloudFront, and put it in a trusted key group. Store the PEM private key on the worker host in a file readable only by its service account.
3. Require the trusted key group on the distribution behaviors, including the default behavior. For `hls/assets/*`, enable GET and HEAD over HTTPS and use a cache policy such as `CachingOptimized`. Add the managed `SimpleCORS` response headers policy for cross-origin viewer requests. The S3 bucket policy limits this distribution to the HLS asset prefix. Live playlists still use their signed S3 URLs.
4. Set the following in the HLS worker's environment and restart the worker after the distribution is deployed:

   ```dotenv
   MIRRORLINK_HLS_CDN_URL=https://your-distribution.cloudfront.net
   MIRRORLINK_HLS_CDN_KEY_ID=your-cloudfront-public-key-id
   MIRRORLINK_HLS_CDN_KEY_FILE=/secure/path/to/cloudfront-private-key.pem
   MIRRORLINK_HLS_CDN_SCREENS=your-pilot-screen-id
   ```

5. Verify playback on the pilot screen. In the browser Network tab, confirm `.m3u8` requests still go to S3 and `.ts` requests go to CloudFront. Check that an unsigned CloudFront segment request returns 403 and that another screen still gets its segments from S3. To roll back, remove `MIRRORLINK_HLS_CDN_URL`, restart the worker, and reload the pilot viewer.

To enable CloudFront for every screen processed by the worker, set `MIRRORLINK_HLS_CDN_SCREENS=*` in the worker environment and restart it. Leave `MIRRORLINK_HLS_SCREENS` unset if the worker should discover every registered screen.

## CloudFront delivery for public QR folders

Configure cache behaviors for `contents/*` and `menus/*` on the private S3 REST origin. Use Origin Access Control and scope its bucket-policy grant to those prefixes and the distribution ARN. Require a trusted key group on both behaviors. Use HTTPS and GET/HEAD. Choose a cache policy such as CachingOptimized so visitors requesting the same file share an edge cache entry, and use a price class that includes Europe.

Set these values on the Django API service and restart it:

```dotenv
MIRRORLINK_QR_CDN_URL=https://your-distribution.cloudfront.net
MIRRORLINK_QR_CDN_KEY_ID=your-cloudfront-public-key-id
MIRRORLINK_QR_CDN_KEY_FILE=/secure/path/to/qr-cloudfront-private-key.pem
```

Use a 2048-bit RSA private key readable only by the API service account. Deploy the web viewer so it can retry through a signed S3 URL if CloudFront fails. Verify a QR folder from Finland with the browser cache disabled. Confirm that media requests use CloudFront, that a repeated request has an `X-Cache: Hit from cloudfront` response, and that removing the URL signature results in HTTP 403.

## Resumable media uploads

The media upload page sends original files up to 5,000 MiB directly to S3 in 16 MiB parts. Django authenticates each control request, signs the individual parts, and creates the library record once S3 has assembled the object. Nginx and Django handle only the small control requests for this flow. **Update Screen** still prepares HLS after publication is requested.

Deploy the updated backend and web app together and restart the API service. Serve the web app over HTTPS so the browser can compute upload checksums. In the S3 bucket CORS configuration, allow `PUT` and the `x-amz-checksum-sha256` header from the web app origin while retaining the existing playback rules. The configured AWS principal needs multipart create, upload, list, complete, and abort access to `contents/` as well as access to inspect completed objects. An S3 lifecycle rule can abort abandoned multipart uploads after the desired resume window.

After a page refresh, resume in the same browser by selecting the original file and using the same title, description, and screen. The browser uses the existing session and sends only the parts S3 hasn't already stored.
