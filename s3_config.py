import os
from pathlib import Path
from dotenv import load_dotenv
from functools import lru_cache
import mimetypes
import threading
import time
import urllib.parse
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Load environment variables from .env file
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(os.path.join(BASE_DIR, ".env"))

AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY")
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME") or os.environ.get("AWS_S3_BUCKET_NAME")
AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME") or os.environ.get("AWS_REGION", "ap-southeast-2")
AWS_S3_CUSTOM_DOMAIN = os.environ.get("AWS_S3_CUSTOM_DOMAIN")

_s3_client = None

def get_s3_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
        try:
            _s3_client = boto3.client(
                's3',
                aws_access_key_id=AWS_ACCESS_KEY_ID,
                aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
                region_name=AWS_S3_REGION_NAME,
                endpoint_url=f"https://s3.{AWS_S3_REGION_NAME}.amazonaws.com",
                config=Config(signature_version="s3v4"),
            )
            return _s3_client
        except Exception as e:
            print(f"[AWS S3] Client initialization error: {e}")
            return None
    return None

def is_s3_configured():
    return bool(AWS_STORAGE_BUCKET_NAME and AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY)

def object_url(key):
    domain = AWS_S3_CUSTOM_DOMAIN or f"{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.amazonaws.com"
    return f"https://{domain}/{urllib.parse.quote(key)}"


_presigned_cache = {}
_presigned_cache_lock = threading.Lock()
_PRESIGNED_TTL_SECONDS = 1800


def stored_object_key(url, prefixes):
    if not isinstance(url, str) or not AWS_STORAGE_BUCKET_NAME:
        return None
    parsed = urllib.parse.urlsplit(url)
    bucket = AWS_STORAGE_BUCKET_NAME
    domains = {
        f'{bucket}.s3.amazonaws.com',
        f'{bucket}.s3.{AWS_S3_REGION_NAME}.amazonaws.com',
        AWS_S3_CUSTOM_DOMAIN,
    }
    key = urllib.parse.unquote(parsed.path.lstrip('/'))
    if parsed.scheme != 'https' or not parsed.hostname or parsed.hostname not in domains or not key.startswith(prefixes):
        return None
    return key


@lru_cache(maxsize=1)
def _media_cdn_delivery():
    for prefix in ('MEDIA', 'QR', 'HLS'):
        endpoint = os.getenv(f'MIRRORLINK_{prefix}_CDN_URL', '').strip()
        if not endpoint:
            continue
        from app.cloudfront import cloudfront_endpoint, cloudfront_signer
        endpoint = cloudfront_endpoint(endpoint, f'MIRRORLINK_{prefix}_CDN_URL')
        key_id = os.getenv(f'MIRRORLINK_{prefix}_CDN_KEY_ID', '').strip()
        key_file = os.getenv(f'MIRRORLINK_{prefix}_CDN_KEY_FILE', '').strip()
        if bool(key_id) != bool(key_file):
            raise ValueError(f'MIRRORLINK_{prefix}_CDN requires both KEY_ID and KEY_FILE when signing.')
        signer = cloudfront_signer(key_id, key_file) if key_id and key_file else None
        return endpoint, signer
    if AWS_S3_CUSTOM_DOMAIN:
        from app.cloudfront import cloudfront_endpoint
        domain = AWS_S3_CUSTOM_DOMAIN.strip()
        endpoint = domain if domain.startswith('https://') else f'https://{domain}'
        return cloudfront_endpoint(endpoint, 'AWS_S3_CUSTOM_DOMAIN'), None
    return None


def content_preview_url(url, prefixes=('contents/', 'thumbnails/'), use_cdn=True):
    key = stored_object_key(url, prefixes)
    if key is None:
        return None
    if use_cdn:
        try:
            delivery = _media_cdn_delivery()
        except (OSError, ValueError, TypeError):
            delivery = None
        if delivery:
            from app.cloudfront import cloudfront_url
            endpoint, signer = delivery
            return cloudfront_url(endpoint, signer, key, 3600)
    bucket = AWS_STORAGE_BUCKET_NAME
    now = time.monotonic()
    with _presigned_cache_lock:
        cached = _presigned_cache.get(key)
        if cached and cached[1] > now:
            return cached[0]
    client = get_s3_client()
    if client is None:
        return None
    signed = client.generate_presigned_url(
        'get_object', Params={'Bucket': bucket, 'Key': key}, ExpiresIn=3600,
    )
    with _presigned_cache_lock:
        if len(_presigned_cache) > 4096:
            _presigned_cache.clear()
        _presigned_cache[key] = (signed, now + _PRESIGNED_TTL_SECONDS)
    return signed


def upload_file_to_s3(file_path, object_name=None, content_type=None, cache_control=None):
    """
    Upload a local file to AWS S3 bucket and return its public URL.
    Returns None if S3 is not configured or upload fails.
    """
    if not is_s3_configured():
        print("[AWS S3] Notice: S3 credentials not fully configured, falling back to local storage.")
        return None

    client = get_s3_client()
    if not client:
        return None

    if object_name is None:
        object_name = f"contents/{os.path.basename(file_path)}"

    if not content_type:
        content_type, _ = mimetypes.guess_type(file_path)
    if not content_type:
        content_type = "application/octet-stream"

    extra_args = {
        'ContentType': content_type
    }
    if cache_control:
        extra_args['CacheControl'] = cache_control

    try:
        print(f"[AWS S3] Uploading {file_path} to s3://{AWS_STORAGE_BUCKET_NAME}/{object_name}...")
        client.upload_file(file_path, AWS_STORAGE_BUCKET_NAME, object_name, ExtraArgs=extra_args)

        url = object_url(object_name)

        print(f"[AWS S3] Upload complete: {url}")
        return url
    except ClientError as e:
        print(f"[AWS S3] Upload error: {e}")
        return None
    except Exception as e:
        print(f"[AWS S3] Unexpected error: {e}")
        return None

def delete_file_from_s3(url_or_key):
    """
    Deletes an object from the configured AWS S3 bucket using its URL or object key.
    """
    if not is_s3_configured() or not url_or_key:
        return False

    client = get_s3_client()
    if not client:
        return False

    try:
        parsed = urllib.parse.urlparse(url_or_key)
        if parsed.scheme and parsed.netloc:
            # Strip leading slash
            key = parsed.path.lstrip('/')
        else:
            key = url_or_key

        print(f"[AWS S3] Deleting object '{key}' from bucket '{AWS_STORAGE_BUCKET_NAME}'...")
        client.delete_object(Bucket=AWS_STORAGE_BUCKET_NAME, Key=key)
        return True
    except Exception as e:
        print(f"[AWS S3] Delete error: {e}")
        return False
