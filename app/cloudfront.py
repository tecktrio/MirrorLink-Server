"""Signing for private CloudFront delivery."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from botocore.signers import CloudFrontSigner
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def cloudfront_endpoint(value, variable):
    endpoint = value.strip().rstrip('/')
    url = urlsplit(endpoint)
    if url.scheme != 'https' or not url.hostname or url.netloc != url.hostname or url.path or url.query or url.fragment:
        raise ValueError(f'{variable} must be an HTTPS hostname.')
    return endpoint


def cloudfront_signer(key_id, key_file):
    private_key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password=None)
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size != 2048:
        raise ValueError('CloudFront segment delivery requires a 2048-bit RSA key.')

    def sign(message):
        return private_key.sign(message, padding.PKCS1v15(), hashes.SHA1())

    return CloudFrontSigner(key_id, sign)



def cloudfront_url(endpoint, signer, key, lifetime):
    url = f'{endpoint}/{quote(key)}'
    if signer is None:
        return url
    return signer.generate_presigned_url(
        url,
        date_less_than=datetime.now(timezone.utc) + timedelta(seconds=lifetime),
    )
