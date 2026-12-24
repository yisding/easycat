"""Turning a written reply into text that sounds right when it is spoken.

``sentences`` cuts a streamed reply into pieces that are safe to speak,
``open_markdown`` holds back text that stops inside a Markdown span,
``markdown`` strips the markup, and ``processors`` holds the output processors
that an app can choose, such as pauses and pronunciation.
"""
