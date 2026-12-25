"""Plumbing that several packages use and no application should import.

Nothing here knows about speech, sessions or phone calls. The modules own
background tasks, bounded cleanup, environment reading, logging, telemetry,
optional installs and the provider catalogs. They may change in any release.
"""
