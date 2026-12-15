"""LLM_FALLBACK_DISABLED removes dead fallbacks but never the primary."""
from backend.llm import router


def _fake_configured(monkeypatch):
    monkeypatch.setattr(router, "_provider_configured", lambda cfg: True)


def test_disabled_providers_removed(monkeypatch):
    _fake_configured(monkeypatch)
    monkeypatch.setenv("LLM_FALLBACK_DISABLED", "kie,openrouter,openrouter-gemini,xai")
    chain = router.build_provider_chain("general")
    provs = [cfg.provider.lower() for _, cfg in chain]
    assert provs[0] == "omniroute"
    assert not {"kie", "openrouter", "openrouter-gemini", "xai"} & set(provs[1:])
    assert "openai" in provs


def test_no_env_keeps_chain(monkeypatch):
    _fake_configured(monkeypatch)
    monkeypatch.delenv("LLM_FALLBACK_DISABLED", raising=False)
    provs = [cfg.provider.lower() for _, cfg in router.build_provider_chain("general")]
    assert "xai" in provs and "kie" in provs


def test_primary_never_removed(monkeypatch):
    _fake_configured(monkeypatch)
    monkeypatch.setenv("LLM_FALLBACK_DISABLED", "omniroute")
    chain = router.build_provider_chain("general")
    assert chain[0][1].provider.lower() == "omniroute"
