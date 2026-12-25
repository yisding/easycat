"""Phone calls: the servers a carrier connects to, and what a bot does on the line.

* Answering: ``twilio_server`` and ``telnyx_server`` take the carrier's webhook and its
  audio stream. ``twilio_app`` and ``telnyx_app`` read their settings from the
  environment, ``twiml`` and ``telnyx_webhooks`` speak each carrier's protocol, and
  ``stream_tokens`` lets only the call's own stream in.
* Calling: ``outbound`` places a call. ``call_state`` follows it, with ``voicemail``,
  ``screening`` and ``ivr`` for whatever answers. ``compliance``, ``retry`` and
  ``number_health`` decide whether and when to call.
* During a call: ``dtmf`` reads the keys the caller presses, ``session_actions``
  transfers or ends the call, and ``call_identity`` says who is on it.

``config`` holds the settings, and ``wiring`` connects these parts to a session. The
audio itself travels through :mod:`easycat.transports`.

A module is imported only when it is accessed, so that a bot without a phone never loads
them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.audio.dtmf_tones import DTMFToneConfig as DTMFToneConfig
    from easycat.audio.dtmf_tones import DTMFTonePlayback as DTMFTonePlayback
    from easycat.audio.dtmf_tones import render_dtmf_mulaw as render_dtmf_mulaw
    from easycat.audio.dtmf_tones import render_dtmf_pcm16 as render_dtmf_pcm16
    from easycat.telephony.call_identity import CallIdentity as CallIdentity
    from easycat.telephony.compliance import AIDisclosureConfig as AIDisclosureConfig
    from easycat.telephony.compliance import AsyncDNCStore as AsyncDNCStore
    from easycat.telephony.compliance import CallBlocked as CallBlocked
    from easycat.telephony.compliance import DNCList as DNCList
    from easycat.telephony.compliance import DNCStore as DNCStore
    from easycat.telephony.compliance import SQLiteDNCList as SQLiteDNCList
    from easycat.telephony.compliance import check_calling_hours as check_calling_hours
    from easycat.telephony.compliance import lookup_timezone as lookup_timezone
    from easycat.telephony.config import OutboundCallConfig as OutboundCallConfig
    from easycat.telephony.config import TelephonyConfig as TelephonyConfig
    from easycat.telephony.config import VoicemailDetectionConfig as VoicemailDetectionConfig
    from easycat.telephony.dtmf import DTMFAggregator as DTMFAggregator
    from easycat.telephony.dtmf import DTMFAggregatorConfig as DTMFAggregatorConfig
    from easycat.telephony.dtmf import parse_twilio_dtmf_message as parse_twilio_dtmf_message
    from easycat.telephony.ivr import DTMFDelivery as DTMFDelivery
    from easycat.telephony.ivr import InBandDTMFDelivery as InBandDTMFDelivery
    from easycat.telephony.ivr import IVRAction as IVRAction
    from easycat.telephony.ivr import IVRActionType as IVRActionType
    from easycat.telephony.ivr import IVRDTMFSender as IVRDTMFSender
    from easycat.telephony.ivr import IVRNavigator as IVRNavigator
    from easycat.telephony.ivr import IVRNavigatorConfig as IVRNavigatorConfig
    from easycat.telephony.number_health import CallDispositionTracker as CallDispositionTracker
    from easycat.telephony.number_health import NumberHealthMonitor as NumberHealthMonitor
    from easycat.telephony.outbound import OutboundCallManager as OutboundCallManager
    from easycat.telephony.outbound import OutboundCallManagerState as OutboundCallManagerState
    from easycat.telephony.outbound import emit_call_status as emit_call_status
    from easycat.telephony.outbound import parse_call_status_callback as parse_call_status_callback
    from easycat.telephony.retry import RetryDecision as RetryDecision
    from easycat.telephony.retry import RetryStrategy as RetryStrategy
    from easycat.telephony.retry import RetryStrategyConfig as RetryStrategyConfig
    from easycat.telephony.screening import CallScreeningDetector as CallScreeningDetector
    from easycat.telephony.screening import ScreeningResponse as ScreeningResponse
    from easycat.telephony.session_actions import (
        TwilioSessionActionConfig as TwilioSessionActionConfig,
    )
    from easycat.telephony.session_actions import (
        TwilioSessionActionExecutor as TwilioSessionActionExecutor,
    )
    from easycat.telephony.telnyx_app import TelnyxAppSettings as TelnyxAppSettings
    from easycat.telephony.telnyx_app import (
        telnyx_app_settings_from_env as telnyx_app_settings_from_env,
    )
    from easycat.telephony.telnyx_server import TelnyxServerConfig as TelnyxServerConfig
    from easycat.telephony.telnyx_webhooks import build_answer_payload as build_answer_payload
    from easycat.telephony.telnyx_webhooks import build_dial_payload as build_dial_payload
    from easycat.telephony.telnyx_webhooks import (
        build_stream_parameters as build_stream_parameters,
    )
    from easycat.telephony.telnyx_webhooks import decode_client_state as decode_client_state
    from easycat.telephony.telnyx_webhooks import encode_client_state as encode_client_state
    from easycat.telephony.telnyx_webhooks import (
        parse_telnyx_call_event as parse_telnyx_call_event,
    )
    from easycat.telephony.telnyx_webhooks import parse_telnyx_webhook as parse_telnyx_webhook
    from easycat.telephony.telnyx_webhooks import (
        telnyx_webhook_idempotency_key as telnyx_webhook_idempotency_key,
    )
    from easycat.telephony.telnyx_webhooks import (
        verify_telnyx_webhook_signature as verify_telnyx_webhook_signature,
    )
    from easycat.telephony.twilio_app import TwilioAppSettings as TwilioAppSettings
    from easycat.telephony.twilio_app import TwilioCallSessionIndex as TwilioCallSessionIndex
    from easycat.telephony.twilio_app import bearer_token_matches as bearer_token_matches
    from easycat.telephony.twilio_app import (
        twilio_app_settings_from_env as twilio_app_settings_from_env,
    )
    from easycat.telephony.twilio_server import TwilioServerConfig as TwilioServerConfig
    from easycat.telephony.twiml import TwilioWebhookSignatureError as TwilioWebhookSignatureError
    from easycat.telephony.twiml import (
        compute_twilio_webhook_signature as compute_twilio_webhook_signature,
    )
    from easycat.telephony.twiml import parse_gather_webhook as parse_gather_webhook
    from easycat.telephony.twiml import reconstruct_public_url as reconstruct_public_url
    from easycat.telephony.twiml import (
        twilio_form_items_from_request as twilio_form_items_from_request,
    )
    from easycat.telephony.twiml import (
        twilio_public_url_from_request as twilio_public_url_from_request,
    )
    from easycat.telephony.twiml import (
        twilio_stream_parameters_from_form as twilio_stream_parameters_from_form,
    )
    from easycat.telephony.twiml import (
        twilio_webhook_idempotency_key as twilio_webhook_idempotency_key,
    )
    from easycat.telephony.twiml import twiml_dial_number as twiml_dial_number
    from easycat.telephony.twiml import twiml_dial_send_digits as twiml_dial_send_digits
    from easycat.telephony.twiml import twiml_gather as twiml_gather
    from easycat.telephony.twiml import twiml_hangup as twiml_hangup
    from easycat.telephony.twiml import twiml_play_digits as twiml_play_digits
    from easycat.telephony.twiml import twiml_redirect as twiml_redirect
    from easycat.telephony.twiml import twiml_reject as twiml_reject
    from easycat.telephony.twiml import twiml_say_and_hangup as twiml_say_and_hangup
    from easycat.telephony.twiml import (
        validate_twilio_webhook_signature as validate_twilio_webhook_signature,
    )
    from easycat.telephony.voicemail import VoicemailDetector as VoicemailDetector
    from easycat.telephony.voicemail import VoicemailDetectorConfig as VoicemailDetectorConfig
    from easycat.telephony.voicemail import VoicemailPolicy as VoicemailPolicy
    from easycat.telephony.voicemail import VoicemailPolicyConfig as VoicemailPolicyConfig
    from easycat.telephony.voicemail import VoicemailPolicyHandler as VoicemailPolicyHandler
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            # Settings, and who is calling
            "CallIdentity": "easycat.telephony.call_identity",
            "OutboundCallConfig": "easycat.telephony.config",
            "TelephonyConfig": "easycat.telephony.config",
            "VoicemailDetectionConfig": "easycat.telephony.config",
            # Servers
            "TelnyxServerConfig": "easycat.telephony.telnyx_server",
            "TwilioServerConfig": "easycat.telephony.twilio_server",
            # DTMF
            "DTMFAggregator": "easycat.telephony.dtmf",
            "DTMFAggregatorConfig": "easycat.telephony.dtmf",
            "parse_twilio_dtmf_message": "easycat.telephony.dtmf",
            # In-band DTMF tone synthesis
            "DTMFToneConfig": "easycat.audio.dtmf_tones",
            "DTMFTonePlayback": "easycat.audio.dtmf_tones",
            "render_dtmf_mulaw": "easycat.audio.dtmf_tones",
            "render_dtmf_pcm16": "easycat.audio.dtmf_tones",
            # TwiML helpers
            "compute_twilio_webhook_signature": "easycat.telephony.twiml",
            "parse_gather_webhook": "easycat.telephony.twiml",
            "reconstruct_public_url": "easycat.telephony.twiml",
            "twilio_form_items_from_request": "easycat.telephony.twiml",
            "twilio_public_url_from_request": "easycat.telephony.twiml",
            "twilio_stream_parameters_from_form": "easycat.telephony.twiml",
            "twilio_webhook_idempotency_key": "easycat.telephony.twiml",
            "TwilioWebhookSignatureError": "easycat.telephony.twiml",
            "twiml_dial_number": "easycat.telephony.twiml",
            "twiml_dial_send_digits": "easycat.telephony.twiml",
            "twiml_gather": "easycat.telephony.twiml",
            "twiml_hangup": "easycat.telephony.twiml",
            "twiml_play_digits": "easycat.telephony.twiml",
            "twiml_redirect": "easycat.telephony.twiml",
            "twiml_reject": "easycat.telephony.twiml",
            "twiml_say_and_hangup": "easycat.telephony.twiml",
            "validate_twilio_webhook_signature": "easycat.telephony.twiml",
            # Twilio app settings
            "TwilioAppSettings": "easycat.telephony.twilio_app",
            "TwilioCallSessionIndex": "easycat.telephony.twilio_app",
            "bearer_token_matches": "easycat.telephony.twilio_app",
            "twilio_app_settings_from_env": "easycat.telephony.twilio_app",
            # Telnyx protocol helpers
            "build_answer_payload": "easycat.telephony.telnyx_webhooks",
            "build_dial_payload": "easycat.telephony.telnyx_webhooks",
            "build_stream_parameters": "easycat.telephony.telnyx_webhooks",
            "decode_client_state": "easycat.telephony.telnyx_webhooks",
            "encode_client_state": "easycat.telephony.telnyx_webhooks",
            "parse_telnyx_call_event": "easycat.telephony.telnyx_webhooks",
            "parse_telnyx_webhook": "easycat.telephony.telnyx_webhooks",
            "telnyx_webhook_idempotency_key": "easycat.telephony.telnyx_webhooks",
            "verify_telnyx_webhook_signature": "easycat.telephony.telnyx_webhooks",
            # Telnyx app settings
            "TelnyxAppSettings": "easycat.telephony.telnyx_app",
            "telnyx_app_settings_from_env": "easycat.telephony.telnyx_app",
            # Voicemail
            "VoicemailDetector": "easycat.telephony.voicemail",
            "VoicemailDetectorConfig": "easycat.telephony.voicemail",
            "VoicemailPolicy": "easycat.telephony.voicemail",
            "VoicemailPolicyConfig": "easycat.telephony.voicemail",
            "VoicemailPolicyHandler": "easycat.telephony.voicemail",
            # Outbound calls
            "OutboundCallManager": "easycat.telephony.outbound",
            "OutboundCallManagerState": "easycat.telephony.outbound",
            "emit_call_status": "easycat.telephony.outbound",
            "parse_call_status_callback": "easycat.telephony.outbound",
            # Session actions
            "TwilioSessionActionConfig": "easycat.telephony.session_actions",
            "TwilioSessionActionExecutor": "easycat.telephony.session_actions",
            # Call screening
            "CallScreeningDetector": "easycat.telephony.screening",
            "ScreeningResponse": "easycat.telephony.screening",
            # IVR navigator
            "DTMFDelivery": "easycat.telephony.ivr",
            "InBandDTMFDelivery": "easycat.telephony.ivr",
            "IVRAction": "easycat.telephony.ivr",
            "IVRActionType": "easycat.telephony.ivr",
            "IVRDTMFSender": "easycat.telephony.ivr",
            "IVRNavigator": "easycat.telephony.ivr",
            "IVRNavigatorConfig": "easycat.telephony.ivr",
            # Compliance / DNC
            "AIDisclosureConfig": "easycat.telephony.compliance",
            "AsyncDNCStore": "easycat.telephony.compliance",
            "CallBlocked": "easycat.telephony.compliance",
            "DNCList": "easycat.telephony.compliance",
            "DNCStore": "easycat.telephony.compliance",
            "SQLiteDNCList": "easycat.telephony.compliance",
            "check_calling_hours": "easycat.telephony.compliance",
            "lookup_timezone": "easycat.telephony.compliance",
            # Number health + retries
            "CallDispositionTracker": "easycat.telephony.number_health",
            "NumberHealthMonitor": "easycat.telephony.number_health",
            "RetryDecision": "easycat.telephony.retry",
            "RetryStrategy": "easycat.telephony.retry",
            "RetryStrategyConfig": "easycat.telephony.retry",
        },
    )
