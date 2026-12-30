#!/usr/bin/env python
"""
Encryption Key Setup Script for LeadPilot

This script helps generate and configure a persistent encryption key.
Run this BEFORE starting the application for the first time.

Usage:
    python setup_encryption_key.py
"""

import os
import sys
from pathlib import Path

def generate_key():
    """Generate a new Fernet encryption key."""
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode()


def read_env_file(env_path):
    """Read the .env file and return lines."""
    if not env_path.exists():
        return []
    return env_path.read_text().split('\n')


def write_env_file(env_path, lines):
    """Write lines to the .env file."""
    env_path.write_text('\n'.join(lines))


def find_encryption_key_line(lines):
    """Find the index of LEADPILOT_ENCRYPTION_KEY line."""
    for i, line in enumerate(lines):
        if line.strip().startswith('LEADPILOT_ENCRYPTION_KEY'):
            return i
    return None


def setup_encryption_key():
    """Main setup function."""
    print("\n" + "=" * 70)
    print("LeadPilot Encryption Key Setup")
    print("=" * 70 + "\n")

    base_dir = Path(__file__).parent
    env_path = base_dir / ".env"

    print(f"Working directory: {base_dir}")
    print(f"Environment file: {env_path}\n")

    # Check if .env exists
    if not env_path.exists():
        print("❌ ERROR: .env file not found!")
        print(f"   Please create .env file at: {env_path}")
        return False

    # Read current .env
    lines = read_env_file(env_path)

    # Check current state
    key_line_idx = find_encryption_key_line(lines)
    if key_line_idx is not None:
        current_line = lines[key_line_idx]
        # Extract the value part
        if '=' in current_line:
            key_part = current_line.split('=', 1)[1].strip()
            if key_part and key_part != '':
                print("✓ Encryption key already configured!")
                print(f"  Key (masked): {key_part[:10]}...{key_part[-5:]}")
                print("\n  To regenerate a key (WARNING: this will break existing credentials):")
                print("  1. Run this script again")
                print("  2. Choose option to generate new key")
                print("  3. Re-enter all SMTP passwords and API keys\n")
                choice = input("Continue? (y/n): ").strip().lower()
                if choice != 'y':
                    return True

    print("\nGenerating new encryption key...\n")
    
    # Generate new key
    new_key = generate_key()
    
    print("✓ Key generated successfully!\n")
    print("=" * 70)
    print("New Encryption Key:")
    print("=" * 70)
    print(new_key)
    print("=" * 70 + "\n")
    
    print("⚠️  IMPORTANT: Save this key in a safe place!")
    print("   This key is used to encrypt and decrypt all credentials.\n")

    # Update .env file
    if key_line_idx is not None:
        # Update existing line
        lines[key_line_idx] = f"LEADPILOT_ENCRYPTION_KEY={new_key}"
    else:
        # Add new line after DATABASE_URL or at beginning
        if lines:
            # Try to find a good insertion point (after DATABASE_URL comment)
            inserted = False
            for i, line in enumerate(lines):
                if line.strip().startswith("# ") and "Database" in line:
                    # Insert after the next non-empty line
                    for j in range(i, len(lines)):
                        if not lines[j].strip():
                            lines.insert(j + 1, f"LEADPILOT_ENCRYPTION_KEY={new_key}")
                            inserted = True
                            break
                    if inserted:
                        break
            if not inserted:
                # Just insert at the beginning
                lines.insert(0, f"LEADPILOT_ENCRYPTION_KEY={new_key}")
        else:
            lines.append(f"LEADPILOT_ENCRYPTION_KEY={new_key}")

    # Write updated .env
    try:
        write_env_file(env_path, lines)
        print("✓ Updated .env file successfully!\n")
    except Exception as e:
        print(f"❌ ERROR: Failed to write .env file: {e}\n")
        print("   Add this line manually to .env:")
        print(f"   LEADPILOT_ENCRYPTION_KEY={new_key}\n")
        return False

    # Validate the key
    print("Validating encryption key...\n")
    try:
        from backend.core.security import reset_encryption_validation, validate_encryption_on_startup
        import importlib
        
        # Reload the module to pick up new .env
        os.environ["LEADPILOT_ENCRYPTION_KEY"] = new_key
        reset_encryption_validation()
        
        is_valid, error = validate_encryption_on_startup()
        if is_valid:
            print("✓ Encryption key validated successfully!\n")
        else:
            print(f"❌ ERROR: Encryption key validation failed: {error}\n")
            return False
    except Exception as e:
        print(f"⚠️  Warning: Could not fully validate (OK for first setup): {e}\n")

    print("=" * 70)
    print("✓ Setup Complete!")
    print("=" * 70)
    print("\nNext steps:")
    print("  1. Start the application: uvicorn app:app --reload")
    print("  2. Go to Settings → SMTP Senders to add email accounts")
    print("  3. Go to Settings → AI Provider Manager to add API keys")
    print("  4. All credentials will be automatically encrypted\n")
    
    print("⚠️  IMPORTANT REMINDERS:")
    print("  - Never change LEADPILOT_ENCRYPTION_KEY after adding credentials")
    print("  - If you must change it, all credentials must be re-entered")
    print("  - Backup your .env file securely")
    print("  - Never commit .env to version control\n")

    return True


if __name__ == "__main__":
    try:
        success = setup_encryption_key()
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        print("\n\n✗ Setup cancelled by user")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ ERROR: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
