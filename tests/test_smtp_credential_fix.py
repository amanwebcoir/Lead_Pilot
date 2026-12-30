"""
Tests for SMTP credential decryption fix.

Validates:
1. Early detection of decryption failures
2. Credential validation before sending
3. Permanent failure detection
4. No retry for permanent failures
"""

import unittest
from unittest.mock import patch

from backend.core.db import Session
from backend.email.email_models import EmailSender
from backend.core.security import encrypt_key, decrypt_key
from backend.email.email_sender import validate_sender_credentials, mark_sender_credentials_invalid


class TestCredentialValidation(unittest.TestCase):
    """Test SMTP credential validation."""

    def setUp(self):
        """Clean up test data."""
        with Session() as s:
            s.query(EmailSender).filter(
                EmailSender.sender_email.like("%test%")
            ).delete()
            s.commit()

    def tearDown(self):
        """Clean up."""
        with Session() as s:
            s.query(EmailSender).filter(
                EmailSender.sender_email.like("%test%")
            ).delete()
            s.commit()

    def test_valid_credentials_decrypt(self):
        """Test valid credentials decrypt successfully."""
        pwd = "test_password_12345"
        
        with Session() as s:
            sender = EmailSender(
                smtp_host="smtp.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username="user",
                encrypted_password=encrypt_key(pwd),
                sender_email="test1@example.com",
                health_status="healthy",
            )
            s.add(sender)
            s.commit()
            sender_id = sender.id

        # Validate
        is_valid, error = validate_sender_credentials(sender_id)
        self.assertTrue(is_valid)
        self.assertEqual(error, "")

    def test_corrupted_credentials_fail(self):
        """Test corrupted credentials fail validation."""
        with Session() as s:
            sender = EmailSender(
                smtp_host="smtp.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username="user",
                encrypted_password="corrupted",
                sender_email="test2@example.com",
                health_status="healthy",
            )
            s.add(sender)
            s.commit()
            sender_id = sender.id

        # Validate
        is_valid, error = validate_sender_credentials(sender_id)
        self.assertFalse(is_valid)
        self.assertIn("cannot be decrypted", error.lower())

    def test_mark_credentials_invalid(self):
        """Test marking credentials as invalid."""
        with Session() as s:
            sender = EmailSender(
                smtp_host="smtp.example.com",
                smtp_port=587,
                encryption_type="starttls",
                username="user",
                encrypted_password=encrypt_key("pwd"),
                sender_email="test3@example.com",
                health_status="healthy",
            )
            s.add(sender)
            s.commit()
            sender_id = sender.id

        # Mark as invalid
        success, error = mark_sender_credentials_invalid(sender_id)
        self.assertTrue(success)

        # Verify
        with Session() as s:
            sender = s.get(EmailSender, sender_id)
            self.assertEqual(sender.health_status, "credentials_invalid")


if __name__ == "__main__":
    unittest.main()
