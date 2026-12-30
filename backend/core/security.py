"""
API key encryption/decryption utilities for LeadPilot.

Uses Fernet symmetric encryption with a persistent key from LEADPILOT_ENCRYPTION_KEY.

CRITICAL: The encryption key MUST be set in .env and must be validated on startup.
Never silently generate temporary keys or the application will not be able to decrypt
existing credentials after restart.

Key management:
- Key must be set via LEADPILOT_ENCRYPTION_KEY environment variable
- Generate via: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
- Store in .env file permanently
- Never change the key after encrypting credentials (all existing encryptions will fail)
"""

import logging
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

# Global state for encryption key validation
_encryption_key: Optional[str] = None
_encryption_validated = False
_validation_error: Optional[str] = None


class EncryptionKeyError(Exception):
    """Raised when encryption key is missing or invalid."""
    pass


def _validate_and_load_encryption_key() -> str:
    """
    Validate and load the encryption key from environment.
    
    Raises:
        EncryptionKeyError: If key is missing, empty, or invalid
    
    Returns:
        The validated encryption key string
    """
    global _encryption_key, _encryption_validated, _validation_error
    
    if _encryption_validated:
        if _validation_error:
            raise EncryptionKeyError(_validation_error)
        return _encryption_key
    
    key = (os.getenv("LEADPILOT_ENCRYPTION_KEY") or "").strip()
    
    if not key:
        error_msg = (
            "LEADPILOT_ENCRYPTION_KEY not set in .env file. "
            "This is required for encrypting and decrypting API keys and passwords. "
            "Generate a key with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\" "
            "and add it to your .env file as LEADPILOT_ENCRYPTION_KEY=<generated-key>"
        )
        _validation_error = error_msg
        _encryption_validated = True
        raise EncryptionKeyError(error_msg)
    
    # Validate the key format
    try:
        # Fernet keys must be 44 URL-safe base64-encoded bytes
        if len(key) != 44:
            error_msg = (
                f"LEADPILOT_ENCRYPTION_KEY has invalid length ({len(key)} chars, expected 44). "
                "Make sure you copied the entire key from: "
                "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
            _validation_error = error_msg
            _encryption_validated = True
            raise EncryptionKeyError(error_msg)
        
        # Try to create a Fernet instance to validate the key format
        test_fernet = Fernet(key.encode())
        
        # Quick test: encrypt and decrypt a test string
        test_plaintext = "test"
        test_encrypted = test_fernet.encrypt(test_plaintext.encode())
        test_decrypted = test_fernet.decrypt(test_encrypted).decode()
        if test_decrypted != test_plaintext:
            raise ValueError("Encryption/decryption roundtrip failed")
        
        _encryption_key = key
        _encryption_validated = True
        logger.info("Encryption key validated successfully")
        return key
    
    except (ValueError, InvalidToken) as e:
        error_msg = (
            f"LEADPILOT_ENCRYPTION_KEY is invalid: {e}. "
            "Make sure it was generated with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
        _validation_error = error_msg
        _encryption_validated = True
        raise EncryptionKeyError(error_msg)
    except Exception as e:
        error_msg = f"Failed to validate encryption key: {e}"
        _validation_error = error_msg
        _encryption_validated = True
        raise EncryptionKeyError(error_msg)


def _get_fernet() -> Fernet:
    """
    Get a Fernet instance with the validated encryption key.
    
    Raises:
        EncryptionKeyError: If key is missing or invalid
    
    Returns:
        A Fernet instance ready for encryption/decryption
    """
    key = _validate_and_load_encryption_key()
    return Fernet(key.encode())


def encrypt_key(plaintext: str) -> str:
    """
    Encrypt a plaintext API key or password to a base64 Fernet token string.
    
    Args:
        plaintext: The plaintext secret to encrypt
    
    Returns:
        The encrypted token string, or empty string if plaintext is empty
    
    Raises:
        EncryptionKeyError: If encryption key is invalid
    """
    if not plaintext:
        return ""
    try:
        return _get_fernet().encrypt(plaintext.encode()).decode()
    except EncryptionKeyError:
        # Re-raise encryption key errors
        raise
    except Exception as e:
        logger.error(f"Encryption failed: {e}")
        raise


def decrypt_key(token: str) -> str:
    """
    Decrypt a Fernet token string back to plaintext.
    
    Returns empty string if decryption fails (graceful degradation for missing keys).
    This allows the UI to show a warning but not crash.
    
    Args:
        token: The encrypted token to decrypt
    
    Returns:
        The plaintext secret, or empty string if:
        - token is empty
        - encryption key is not configured (gracefully)
        - token is invalid
        - decryption fails for any reason
    """
    if not token:
        return ""
    
    try:
        return _get_fernet().decrypt(token.encode()).decode()
    except EncryptionKeyError as e:
        # Key is missing or invalid - log but don't crash
        logger.warning(f"Cannot decrypt token: {e}")
        return ""
    except InvalidToken:
        # Token was encrypted with a different key or is corrupted
        logger.warning("Failed to decrypt token — the encryption key may have changed or the token is corrupted")
        return ""
    except Exception as e:
        logger.warning(f"Decryption failed: {e}")
        return ""


def validate_encryption_on_startup() -> tuple[bool, str]:
    """
    Validate encryption key on application startup.
    
    Call this early in app initialization to ensure encryption is properly configured.
    
    Returns:
        (is_valid, error_message)
        - is_valid: True if encryption key is configured and valid
        - error_message: Human-readable error message if invalid, empty string if valid
    """
    try:
        _validate_and_load_encryption_key()
        return True, ""
    except EncryptionKeyError as e:
        return False, str(e)


def mask_key(plaintext: str) -> str:
    """
    Return a masked version: first 4 chars + '...' + last 4 chars.
    
    Args:
        plaintext: The plaintext secret to mask
    
    Returns:
        Masked version of the secret for display purposes
    """
    if not plaintext:
        return ""
    if len(plaintext) <= 8:
        return "****"
    return plaintext[:4] + "..." + plaintext[-4:]


def reset_encryption_validation() -> None:
    """
    Reset encryption validation state.
    
    Used for testing to allow re-validation after changing environment.
    """
    global _encryption_key, _encryption_validated, _validation_error
    _encryption_key = None
    _encryption_validated = False
    _validation_error = None
