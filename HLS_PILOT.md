# Direct S3 HLS pilot

The web timeline shows whether the server is preparing the feed, has made it available, or needs a retry. These states describe the feed. A TV browser must support native HLS to play it. Browsers without native HLS use standard playback. MQTT still carries eligibility and playback-control updates.

The pilot prepares media as the active schedule is encountered. Publishing a change schedules it for preparation and the previous feed continues during preparation. The initial profile uses 960 × 540 H.264 with AAC and cuts between items. Adaptive profiles, rendered transitions, and preparation of future schedules are outside this pilot. Saved durations previously reported by TVs are estimates. New explicit duration edits are recorded separately as trims. Existing video assets play in full by default.

## Run on a staging screen

1. Install FFmpeg with libx264, AAC, and FFprobe on the worker. The worker must have access to the configured S3 bucket and to the server's `Contents/` directory for locally stored legacy files.
2. Give the S3 credentials read access to original media and read, write, and delete access to the `hls/` prefix. The worker needs S3 permission to distinguish a missing cache index from access denied. Set bucket CORS to allow GET and HEAD from the viewer origin. Keep the HLS prefix private. The worker signs both the playlist and segment URLs. Keep the server clock synchronized.
3. Set the same space-separated `MIRRORLINK_HLS_SCREENS` screen IDs in the API and worker environments. With no IDs, standard playback is the default.
4. Deploy the API, web frontend, and viewer changes together. Run `python manage.py run_live_hls` as a supervised worker. Restart the pilot viewer after releasing its update.
5. On a real TV, verify the reported upload in a mixed timeline and as the only video. Check that it plays in full in both cases. Test pending updates, reconnect, pause and resume, a schedule boundary, and rollback. Dashboard readiness alone does not prove that a TV is displaying the stream.

The worker stores reusable media in `hls/assets/` and writes a rolling manifest to `hls/channels/<screen-id>/<generation>.m3u8`. The playlist uses direct S3 URLs. Segment files are reused across opted-in screens. A lifecycle rule can expire abandoned objects under the channel prefix after a day. Keep prepared assets and their cache indexes outside that rule.

For rollback, remove the screen ID from both environments and restart the API and worker. A connected pilot viewer switches back to standard playback when it next checks the server. The screen retains its pairing.
