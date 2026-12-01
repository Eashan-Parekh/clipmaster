def test_health(client):
    assert client.get("/health").json() == {"status": "ok", "service": "clipmaster-api"}


def test_cross_site_writes_are_refused(client):
    response = client.post("/api/jobs", json={"name": "x"}, headers={"origin": "https://example.com"})
    assert response.status_code == 403


def test_project_list_carries_poster_ids(client):
    client.post("/api/jobs", json={"name": "Empty"})
    listed = client.get("/api/jobs").json()["jobs"]
    assert listed[0]["name"] == "Empty" and listed[0]["thumbs"] == []
