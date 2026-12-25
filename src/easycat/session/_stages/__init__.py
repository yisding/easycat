"""EasyCat pipeline stages: one provider call each, with its journal records.

``session/_components.py`` builds a stage around every provider, and the session
calls the stage's ``execute`` where it would have called the provider. Import a
stage from its own module.
"""
