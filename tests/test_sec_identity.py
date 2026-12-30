"""The package must not ship a personal contact in outbound requests."""

from financial_mcp import sec_edgar


def test_default_user_agent_names_the_project_not_a_person(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    agent = sec_edgar._user_agent()
    assert agent.startswith("financial-mcp-server")
    assert "@" not in agent


def test_user_agent_can_be_set_by_the_operator(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Example Co ops@example.com")
    assert sec_edgar._user_agent() == "Example Co ops@example.com"
