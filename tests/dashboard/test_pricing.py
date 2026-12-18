from tests.utils import login


def test_pricing_page_renders(flask_client):
    login(flask_client)

    r = flask_client.get("/dashboard/pricing", follow_redirects=False)

    assert r.status_code == 200
    assert b"Upgrade to unlock premium features" in r.data
    assert b"proton.me/pass/black-friday" not in r.data
