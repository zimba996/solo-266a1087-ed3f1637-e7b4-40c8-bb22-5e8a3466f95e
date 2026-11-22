"""HTTP-level tests for the drill page and the ``/api/drill`` endpoint."""

import io

from warehouse import service


def csrf(client):
    client.get("/")
    with client.session_transaction() as sess:
        return sess["csrf"]


def csv_file(rows, name="batch.csv"):
    text = "单号,清运月,街道,净重（千克）,修订号\n"
    text += "".join(",".join(str(p) for p in row) + "\n" for row in rows)
    return io.BytesIO(text.encode("utf-8")), name


def post_drill(client, files):
    body = []
    for index, (rows, name) in enumerate(files):
        stream, filename = csv_file(rows, name)
        body.append((stream, filename))
    data = {"files": body}
    return client.post(
        "/api/drill",
        data=data,
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )


def test_drill_page_requires_setup(client):
    page = client.get("/drill")
    assert page.status_code == 200
    assert "选定首个待封月" in page.get_data(as_text=True)


def test_drill_page_renders_after_setup(client, initialized):
    page = client.get("/drill")
    text = page.get_data(as_text=True)
    assert "入仓演练" in text
    assert "2026-10" in text
    assert 'id="drill-form"' in text


def test_drill_requires_csrf(client, initialized):
    response = client.post(
        "/api/drill",
        data={"files": [csv_file([("A1", "2026-10", "城东", 1, 1)])]},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400


def test_drill_endpoint_keeps_formal_ledger_clean(client, initialized):
    response = post_drill(
        client,
        [
            ([("A1", "2026-10", "城东", 100, 1)], "first.csv"),
            ([("A1", "2026-10", "城东", 999, 1)], "bad.csv"),
            ([("N1", "2026-10", "城南", 50, 1)], "third.csv"),
        ],
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["pending_month"] == "2026-10"
    assert payload["accepted_count"] == 2
    assert payload["rejected_count"] == 1

    statuses = [r["status"] for r in payload["results"]]
    assert statuses == ["accepted", "rejected", "accepted"]
    assert payload["results"][1]["details"][0]["ticket_no"] == "A1"

    streets = {r["street"]: r for r in payload["final_table"]["rows"]}
    assert streets["城东"]["current_grams"] == 100_000
    assert streets["城南"]["current_grams"] == 50_000

    state = service.state_view(initialized)
    assert state["batches"] == []
    view = service.month_view(initialized, "2026-10")
    assert view["table"]["rows"] == []


def test_drill_rejects_more_than_five_files(client, initialized):
    files = [([("A1", "2026-10", "城东", 1, 1)], f"f{i}.csv") for i in range(6)]
    response = post_drill(client, files)
    assert response.status_code == 422
    assert "5" in response.get_json()["error"]


def test_drill_without_files_is_rejected(client, initialized):
    response = client.post(
        "/api/drill",
        data={},
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )
    assert response.status_code == 422


def test_drill_link_present_on_dashboard(client, initialized):
    page = client.get("/").get_data(as_text=True)
    assert "/drill" in page
    assert "入仓演练" in page


def test_drill_reports_baseline_snapshot(client, initialized):
    # Formal booking establishes a baseline street aggregate.
    stream, name = csv_file([("A1", "2026-10", "城东", 100, 1)])
    client.post(
        "/api/upload",
        data={"file": (stream, name)},
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )
    response = post_drill(client, [([("N1", "2026-10", "城南", 40, 1)], "d.csv")])
    payload = response.get_json()
    baseline = {r["street"]: r for r in payload["baseline_table"]["rows"]}
    assert baseline["城东"]["total_grams"] == 100_000
    totals = payload["final_table"]["totals"]
    assert totals["current_grams"] == 140_000
