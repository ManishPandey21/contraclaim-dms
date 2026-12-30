"""The Master Contractual Event Register: shared foundation (Phase 1).

``identifiers``  permanent and deterministic identifiers, graph keys;
``views``        the Live Working, Reviewed and Evidence-grade readings, computed;
``lifecycle``    the Event Lifecycle Engine and the state of an obligation, computed;
``store``        collections, indexes and the few writes later phases build on;
``service``      authorised reads for the routes;
``statements``   Phase 2: the statements a letter makes, by rules, and the gate
                 a model's proposals pass (the quote must be on the cited page);
``statement_service``  Phase 2: taking statements from a letter's page text,
                 review, verification, correction, and the party role map.

Records: ``models/event_register.py``. Nothing here writes to the graph or calls
a model, and a letter is read only when a person asks for it; the register is
switched on per deployment by ``EVENT_REGISTER_ENABLED`` (off by default).
"""
