"""Audio data and what EasyCat does to it between the microphone and the models.

``format`` defines :class:`AudioChunk`, the unit of audio that every provider
takes and returns. ``convert`` and ``g711`` change its rate and encoding,
``queue`` bounds how much of it may wait, and ``dtmf_tones`` makes key tones.
``echo_cancellation`` and ``noise_reduction`` clean the microphone signal.
"""
