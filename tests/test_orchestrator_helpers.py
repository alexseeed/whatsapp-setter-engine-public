from whatsapp_setter_engine.services.orchestrator import SetterOrchestrator


def test_stop_detection_variants():
    orchestrator = SetterOrchestrator(
        session=None,
        settings=None,
        close_client=None,
        timelines_client=None,
        calendly_client=None,
        agentic=None,
    )
    assert orchestrator._is_stop("Bitte nicht mehr schreiben")
    assert orchestrator._is_stop("stop")
    assert not orchestrator._is_stop("morgen 17 uhr passt")
