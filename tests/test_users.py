import os
import uuid

os.environ.setdefault("ITJ_API_KEY", "test-key")
os.environ.setdefault("ITJ_DATABASE_URL", "sqlite:///test_itrackjobs.db")

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)

def signup():
    email = f"{uuid.uuid4().hex[:8]}@example.com"
    response = client.post("/signup", json={"email": email})
    assert response.status_code == 201
    return response.json()["api_key"]


def test_signup_gives_a_key():
    key = signup()
    assert len(key) > 20

def test_users_only_see_their_own_jobs():
    alice = signup()
    bob = signup()
    client.post("/jobs", json={"title": "Help Desk", "company": "Acme"},
                headers={"X-API-Key": alice})

    response = client.get("/jobs", headers={"X-API-Key": bob})
    assert response.json() == []

def test_user_cannot_delete_someone_else_job():
    alice = signup()
    bob = signup()
    job = client.post("/jobs", json={"title": "SOC Analyst", "company": "Acme"},
                      headers={"X-API-Key": alice}).json()
    
    response = client.delete(f"/jobs/{job['id']}", headers={"X-API-Key": bob})
    assert response.status_code == 404