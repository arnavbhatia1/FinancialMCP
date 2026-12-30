"""SEC requests identify the project, so users have nothing to configure."""

from financial_mcp import sec_edgar


def test_default_user_agent_is_the_project_and_its_contact(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert sec_edgar._user_agent() == "financial-mcp-server greatestfinancialmcp@gmail.com"


def test_user_agent_can_be_set_by_the_operator(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Example Co ops@example.com")
    assert sec_edgar._user_agent() == "Example Co ops@example.com"
