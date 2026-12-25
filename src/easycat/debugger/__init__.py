"""A page in the browser that shows a call: its words, timing, audio and errors.

It needs the extra: ``uv add 'easycat[debugger]'``.

.. code-block:: python

    from easycat.debugger import serve_bundle, serve_session

    serve_bundle("recording.zip")               # a saved call
    serve_session(session, in_thread=True)      # a session that is running
"""

from easycat.debugger.server import serve_bundle, serve_run_bundle, serve_session

__all__ = ["serve_bundle", "serve_run_bundle", "serve_session"]
