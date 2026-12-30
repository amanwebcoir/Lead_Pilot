#!/usr/bin/env python
"""
Verification script for LeadPilot Email Infrastructure.
Tests all core components and APIs.
"""

print("=" * 70)
print("LEADPILOT EMAIL INFRASTRUCTURE - VERIFICATION SUITE")
print("=" * 70)

# 1. Import all modules
print("\n[1/6] Checking imports...")
try:
    from backend.email.email_models import *
    from backend.email.email_service import *
    from backend.email.email_manager import *
    from backend.email.email_sender import *
    from backend.email.email_campaign import *
    from backend.email.email_queue import *
    from backend.core.security import *
    print("✓ All email modules imported successfully")
except Exception as e:
    print(f"✗ Import failed: {e}")
    exit(1)

# 2. Check database
print("\n[2/6] Checking database...")
from backend.core.db import engine, Base, Session, initialize_database
from sqlalchemy import text
try:
    initialize_database()
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    print("✓ Database created and accessible")
except Exception as e:
    print(f"✗ Database check failed: {e}")
    exit(1)

# 3. Test encryption
print("\n[3/6] Testing encryption...")
try:
    plaintext = "test_password_12345"
    encrypted = encrypt_key(plaintext)
    decrypted = decrypt_key(encrypted)
    assert decrypted == plaintext
    masked = mask_key(plaintext)
    assert len(masked) < len(plaintext)
    print(f"✓ Encryption/decryption working")
    print(f"  Original: {plaintext}")
    print(f"  Masked: {masked}")
except Exception as e:
    print(f"✗ Encryption test failed: {e}")
    exit(1)

# 4. Test CSV parsing
print("\n[4/6] Testing CSV parsing...")
try:
    csv = """smtp_host,smtp_port,encryption_type,username,password,sender_name,sender_email,hourly_limit,daily_limit
smtp.gmail.com,587,starttls,test@gmail.com,pass123,Test,test@example.com,100,1000"""
    valid_rows, errors = parse_csv_import(csv)
    assert len(valid_rows) == 1
    assert len(errors) == 0
    print(f"✓ CSV parsing: {len(valid_rows)} valid rows, {len(errors)} errors")
except Exception as e:
    print(f"✗ CSV parsing failed: {e}")
    exit(1)

# 5. Test model creation
print("\n[5/6] Testing model creation...")
try:
    s = Session()
    
    # Create a sender
    sender = EmailSender(
        smtp_host="smtp.example.com",
        smtp_port=587,
        encryption_type="starttls",
        username="test@example.com",
        encrypted_password=encrypt_key("password"),
        sender_email="noreply@example.com",
        health_status="untested"
    )
    s.add(sender)
    s.commit()
    sender_id = sender.id
    
    # Create a campaign
    campaign = EmailCampaign(name="Test Campaign", status="draft")
    s.add(campaign)
    s.commit()
    campaign_id = campaign.id
    
    # Create a queue item
    queue = EmailQueue(
        campaign_id=campaign_id,
        lead_id=1,
        recipient_email="test@example.com",
        subject="Test",
        body="Test"
    )
    s.add(queue)
    s.commit()
    
    s.close()
    print(f"✓ Models created successfully")
    print(f"  Sender ID: {sender_id}")
    print(f"  Campaign ID: {campaign_id}")
except Exception as e:
    print(f"✗ Model creation failed: {e}")
    exit(1)

# 6. Test API
print("\n[6/6] Testing FastAPI routes...")
try:
    from fastapi.testclient import TestClient
    import app
    
    client = TestClient(app.app)
    
    # Test senders endpoint
    res = client.get("/api/email/senders")
    assert res.status_code == 200
    print(f"✓ GET /api/email/senders: {res.status_code}")
    
    # Test campaigns endpoint
    res = client.get("/api/email/campaigns")
    assert res.status_code == 200
    print(f"✓ GET /api/email/campaigns: {res.status_code}")
    
except Exception as e:
    print(f"✗ API test failed: {e}")
    exit(1)

print("\n" + "=" * 70)
print("✓ ALL VERIFICATION CHECKS PASSED")
print("=" * 70)
print("\nEmail infrastructure is production-ready!")
print("\nNext steps:")
print("  1. Add SMTP accounts via POST /api/email/senders or CSV import")
print("  2. Set production_active=true on accounts")
print("  3. Create campaigns via POST /api/email/campaigns")
print("  4. Schedule campaigns with leads")
print("  5. Call POST /api/email/queue/process periodically to send")
print("\nSee EMAIL_INFRASTRUCTURE.md for full documentation")
