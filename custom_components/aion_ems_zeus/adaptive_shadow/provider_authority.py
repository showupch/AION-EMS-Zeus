"""Signed attestation boundary for an independently deployed meter-data provider."""

from dataclasses import dataclass
from pathlib import Path

from .authority_provisioning import open_watermark, private_directory
from .hardened import canonical
from .historical_reconciliation import ProviderCorrectionBatch
from .key_store import entry_root
from .native_authority import AuthorityBinding
from .signed_finalization import VerifiedFinalizationReader, payload

PROVIDERS = 'aion_ems_zeus_attestation_providers'
MAX_CORRECTIONS = 64


def finalization_message(entry_id, evidence):
    return b'zeus-provider-finalization-v1\0' + entry_id.encode() + b'\0' + payload(evidence)


def correction_message(entry_id, config, event):
    return b'zeus-provider-correction-v1\0' + entry_id.encode() + b'\0' + canonical(config, event)


@dataclass(frozen=True)
class AttestationProvider:
    """Public key and read-only transport installed by trusted integration code."""

    entry_id: str
    public_key: bytes
    fetch_finalization: object
    fetch_corrections: object

    def __post_init__(self):
        if (not isinstance(self.entry_id, str) or not self.entry_id or '\0' in self.entry_id
                or not isinstance(self.public_key, bytes) or len(self.public_key) != 32
                or not callable(self.fetch_finalization) or not callable(self.fetch_corrections)):
            raise ValueError('invalid attestation provider')


def provision_provider(hass, root, entry_id):
    """Attach to an enrolled provider without local signing keys or manual inbox files."""
    provider = hass.data.get(PROVIDERS, {}).get(entry_id)
    if provider is None:
        return None
    if not isinstance(provider, AttestationProvider) or provider.entry_id != entry_id:
        raise ValueError('authority provider entry mismatch')

    # Supported HA installations already use cryptography. Keep the legacy path
    # importable in offline or minimal environments without this dependency.
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    verifier = Ed25519PublicKey.from_public_bytes(provider.public_key)
    root = Path(root)
    path = entry_root(root, entry_id)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with private_directory(root) as root_directory:
        path.mkdir(mode=0o700, exist_ok=True)
        with private_directory(path.name, relative_to=root_directory) as directory:
            watermark = open_watermark(path, directory)

    def current():
        if hass.data.get(PROVIDERS, {}).get(entry_id) is not provider:
            raise ValueError('authority provider changed; reload required')

    def verify(message, signature):
        current()
        if not isinstance(signature, bytes) or len(signature) != 64:
            return False
        try:
            verifier.verify(signature, message)
        except InvalidSignature:
            return False
        return True

    def fetch_finalization(mapping, fingerprint):
        current()
        return provider.fetch_finalization(mapping, fingerprint)

    def verify_finalization(evidence, signature):
        return verify(finalization_message(entry_id, evidence), signature)

    def verify_correction(config, event, signature):
        return verify(correction_message(entry_id, config, event), signature)

    def read_corrections(observed):
        current()
        corrections = provider.fetch_corrections(observed)
        if not isinstance(corrections, tuple) or len(corrections) > MAX_CORRECTIONS:
            raise ValueError('invalid provider correction batch')
        current()
        return ProviderCorrectionBatch(corrections, verify_correction) if corrections else ()

    return AuthorityBinding(entry_id, VerifiedFinalizationReader(
        watermark, fetch_finalization, verify_finalization
    ), read_corrections)
