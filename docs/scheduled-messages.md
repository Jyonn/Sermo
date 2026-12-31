# Scheduled chat messages

GET /chats/<chat_id>/scheduled returns private, non-cacheable schedule data for active members of regular conversations. POST accepts create, edit, cancel, send and hide. Use a fresh UUID request_id per creation, reuse it on retries, and supply id and version on edits, cancellation or immediate delivery. scheduled_at is Unix time in seconds. A reply with SCHEDULE@STALE requires a fresh read.

The preview audience only applies before delivery. Private is the default. Visible allows any current member to read the text, reveal withholds text from everyone except its author. A change from visible cannot undo a previous read. Hide is viewer-specific and only affects the conversation display. Failed reservations are private. Cancelled and delivered rows retain quota and retry identifiers but discard their text.

The creation year and one-year horizon use the Asia/Shanghai calendar. The quota is per User across conversations. Cancellation releases that creation year's credit. Scheduling, editing and sending require VIP. Failed deliveries can be rescheduled without an extra credit or cancelled. The sender and chat permissions are checked again at delivery.

## Operation

1. From the release directory run manage.py check, review manage.py migrate Chat 0033 --plan and apply that target. This includes User 0112. Both changes are additive and existing processes can still insert preference rows.
2. Install deploy/systemd/frienden-scheduled-messages@.service and reload systemd. Start and enable frienden-scheduled-messages@<release>.service, using the backend release directory name for the instance. Keep one worker active. Check the API and worker after each change of release.
3. The worker checks the due index each second. A reservation lock serializes delivery, edits, cancellation and send-now. The normal message and notification writes commit in the same transaction as retiring the reservation. A restart drains missed deliveries. Transient errors retry after 5, 30 and 120 seconds. Check failed counts and the service log without logging text. The --once option drains currently due reservations.
4. For rollback stop the new worker, restore the previous API working directory and restart it. Keep migrations and pending rows intact. Restore a compatible worker to resume deliveries.
