import json
import threading
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse
from bson.objectid import ObjectId
from app.models import administrators_collection, mirror_collection
from app.playlist_content import find_playlist_content


class MirrorConductor:
    """Resolve scheduled media and send MQTT control notifications."""

    def __init__(self, mirror_id):
        self.mirror_id = ObjectId(mirror_id) if not isinstance(mirror_id, ObjectId) else mirror_id
        self.mqtt_client = None
        self.mqtt_missing_config_logged = False

    def _mqtt_connected(self, client, userdata, flags, rc, *extra):
        if rc == 0:
            print(f"[MQTT] Broker connected for mirror {self.mirror_id}", flush=True)
        else:
            print(f"[MQTT] Broker rejected connection for mirror {self.mirror_id}: rc={rc}", flush=True)

    def _mqtt_published(self, client, userdata, mid, *extra):
        print(f"[MQTT] Broker acknowledged publish mirror={self.mirror_id} mid={mid}", flush=True)

    def _eligibility_status(self):
        """Return the mirror status event when playback is not eligible."""
        mirror = mirror_collection.find_one({'$or': [{'_id': self.mirror_id}, {'_id': str(self.mirror_id)}]}, {'administrator_id': 1, 'is_active': 1, 'status': 1})
        if not mirror:
            return {'status_code': 500, 'status_text': 'Subscribed account not found'}
        mirror_status = str(mirror.get('status', '')).strip().lower()
        if mirror.get('is_active') is False or mirror_status in ('inactive', 'disabled'):
            return {'status_code': 600, 'status_text': 'Mirror is inactive'}
        administrator_id = mirror.get('administrator_id')
        owner = None
        if administrator_id is not None:
            queries = [{'_id': administrator_id}, {'_id': str(administrator_id)}]
            try:
                queries.append({'_id': ObjectId(str(administrator_id))})
            except Exception:
                pass
            owner = administrators_collection.find_one({'$or': queries}, {'subscription': 1})
        if not owner:
            return {'status_code': 500, 'status_text': 'Subscribed account not found'}
        # The 0 / month plan is active by default for any registered account
        return None

    def publish(self, event_type, data, retain=False):
        """Publish a JSON event to every display subscribed to this mirror."""
        # Check eligibility at the publish boundary so every MQTT event path,
        # including retained playback state, observes account and mirror changes.
        try:
            status = self._eligibility_status()
        except Exception as exc:
            print(f"[MQTT] Eligibility check failed for mirror {self.mirror_id}: {exc}", flush=True)
            status = {'status_code': 500, 'status_text': 'Subscribed account not found'}
        if status:
            event_type, data, retain = 'eligibility_status', status, True

        broker = os.environ.get('MQTT_BROKER_HOST')
        broker_url = os.environ.get('MQTT_BROKER_URL')
        parsed = None
        secure = False
        if broker_url:
            parsed = urlparse(broker_url if '://' in broker_url else f'mqtt://{broker_url}')
            broker = broker or parsed.hostname
            secure = parsed.scheme in ('mqtts', 'ssl', 'tls')
        if not broker:
            if not self.mqtt_missing_config_logged:
                print(
                    f"[MQTT] Not publishing for mirror {self.mirror_id}: set MQTT_BROKER_HOST or MQTT_BROKER_URL",
                    flush=True
                )
                self.mqtt_missing_config_logged = True
            return
        try:
            import paho.mqtt.client as mqtt
            if self.mqtt_client is None:
                client_id = f"mirrorlink-server-{str(self.mirror_id)}"
                try:
                    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
                except (AttributeError, TypeError):
                    client = mqtt.Client(client_id=client_id)
                username = os.environ.get('MQTT_USERNAME')
                password = os.environ.get('MQTT_PASSWORD')
                if username:
                    client.username_pw_set(username, password)
                if secure:
                    client.tls_set()
                default_port = 8883 if secure else 1883
                port = int(os.environ.get('MQTT_BROKER_PORT') or (parsed.port if parsed else None) or default_port)
                client.on_connect = self._mqtt_connected
                client.on_publish = self._mqtt_published
                print(f"[MQTT] Connecting to {broker}:{port} for mirror {self.mirror_id}", flush=True)
                client.connect_async(broker, port, keepalive=30)
                client.loop_start()
                self.mqtt_client = client
            topic = f"mirror/{self.mirror_id}"
            info = self.mqtt_client.publish(topic, json.dumps({'event': event_type, 'data': data}), qos=1, retain=retain)
            if info.rc == mqtt.MQTT_ERR_SUCCESS:
                print(f"[MQTT] Queued event={event_type} topic={topic} qos=1 retain={retain}", flush=True)
            elif info.rc == mqtt.MQTT_ERR_NO_CONN:
                print(f"[MQTT] Waiting for broker connection before event={event_type} topic={topic}", flush=True)
            else:
                print(f"[MQTT] Publish rejected event={event_type} topic={topic} rc={info.rc}", flush=True)
        except Exception as exc:
            print(f"[MQTT] Publish error mirror={self.mirror_id} event={event_type}: {exc}", flush=True)

    def get_active_content_ids(self, mirror):
        # Check if timeslots exist on mirror
        timeslots = mirror.get('timeslots', [])
        target_content_ids = mirror.get('contents', [])
        
        if timeslots and isinstance(timeslots, list):
            # Check mirror timezone; default to Asia/Kolkata or UTC if not specified
            mirror_tz_str = mirror.get('timezone') or 'Asia/Kolkata'
            try:
                tz = ZoneInfo(mirror_tz_str)
                now = datetime.now(tz)
            except Exception:
                now = datetime.now()
            # 0=Monday, 6=Sunday -> map to standard abbreviations
            day_map = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
            current_day = day_map[now.weekday()]
            current_minutes = now.hour * 60 + now.minute

            matching_slots = []
            default_slot = None

            for slot in timeslots:
                if not isinstance(slot, dict):
                    continue
                if slot.get('is_default') or slot.get('id') == 'default':
                    default_slot = slot
                    continue

                days = [str(d).strip().lower() for d in slot.get('days', [])]
                if days and current_day not in days:
                    continue

                start_str = slot.get('start_time')
                end_str = slot.get('end_time')
                if not start_str or not end_str:
                    continue

                try:
                    sh, sm = map(int, start_str.split(':'))
                    eh, em = map(int, end_str.split(':'))
                    start_mins = sh * 60 + sm
                    end_mins = eh * 60 + em

                    # Calculate slot span (duration in minutes)
                    span_mins = (end_mins - start_mins) % 1440
                    if span_mins == 0:
                        span_mins = 1440

                    # Check if current time falls within slot
                    is_in_slot = False
                    if start_mins < end_mins:
                        is_in_slot = start_mins <= current_minutes < end_mins
                    else: # Overnight slot (e.g. 21:00 to 04:00)
                        is_in_slot = current_minutes >= start_mins or current_minutes < end_mins

                    if is_in_slot:
                        matching_slots.append((span_mins, slot))
                except Exception as ex:
                    print(f"[Conductor] Error parsing slot time {slot}: {ex}")

            if matching_slots:
                # If multiple slots in same timing, priority is to the shortest time slot
                matching_slots.sort(key=lambda x: x[0])
                winning_slot = matching_slots[0][1]
                target_content_ids = winning_slot.get('contents', [])
            elif default_slot:
                target_content_ids = default_slot.get('contents', [])
            else:
                target_content_ids = mirror.get('contents', [])

        return target_content_ids

    def get_active_contents(self, mirror, content_ids=None):
        disabled_set = {str(d) for d in mirror.get('disabled_contents', [])}
        content_durations = mirror.get('content_durations', {})
        photo_duration = mirror.get('photo_duration', 5)
        target_content_ids = self.get_active_content_ids(mirror) if content_ids is None else content_ids
        content_list = []
        for cid in target_content_ids:
            if str(cid) in disabled_set or not ObjectId.is_valid(cid):
                continue
            c_doc = find_playlist_content(ObjectId(cid), mirror.get('administrator_id'))
            if c_doc:
                c = dict(c_doc)
                for k, v in list(c.items()):
                    if isinstance(v, ObjectId):
                        c[k] = str(v)
                    elif hasattr(v, 'isoformat'):
                        c[k] = v.isoformat()
                try:
                    c['duration'] = int(content_durations.get(str(cid), photo_duration))
                except (TypeError, ValueError):
                    c['duration'] = int(photo_duration or 5)
                content_list.append(c)
        return content_list

# Conductor registry
CONDUCTORS = {}
CONDUCTORS_LOCK = threading.Lock()


def get_or_create_conductor(mirror_id):
    mid_str = str(mirror_id)
    with CONDUCTORS_LOCK:
        if mid_str not in CONDUCTORS:
            CONDUCTORS[mid_str] = MirrorConductor(mirror_id)
        return CONDUCTORS[mid_str]

