"""The Master Contractual Event Register: shared foundation (Phase 1).

``identifiers``  permanent and deterministic identifiers, graph keys;
``views``        the Live Working, Reviewed and Evidence-grade readings, computed;
``lifecycle``    the Event Lifecycle Engine and the state of an obligation, computed;
``store``        collections, indexes and the few writes later phases build on;
``service``      authorised reads for the routes.

Records: ``models/event_register.py``. Nothing here writes to the graph, calls
a model or processes a document; the register is switched on per deployment by
``EVENT_REGISTER_ENABLED`` (off by default).
"""
