"""selectors.py: ordered fallback CSS/ARIA selectors for gemini.google.com."""

from __future__ import annotations

from dataclasses import dataclass

from .config import SelectorsConfig


@dataclass(frozen=True)
class SelectorSet:
    composer: tuple[str, ...]
    send_button: tuple[str, ...]
    model_picker_button: tuple[str, ...]
    model_option: tuple[str, ...]
    response_container: tuple[str, ...]
    stop_button: tuple[str, ...]
    sign_in_indicator: tuple[str, ...]
    verification_indicator: tuple[str, ...]
    tool_activity_indicator: tuple[str, ...]
    approval_card: tuple[str, ...]
    task_mode_button: tuple[str, ...]
    chat_mode_button: tuple[str, ...]
    thinking_level_trigger: tuple[str, ...]
    thinking_level_option: tuple[str, ...]
    action_list_container: tuple[str, ...]
    action_item: tuple[str, ...]


_DEFAULTS = SelectorSet(
    composer=(
        'rich-textarea div[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        'textarea[aria-label*="Enter a prompt"]',
        'div.ql-editor[contenteditable="true"]',
        "rich-textarea .ql-editor",
    ),
    send_button=(
        'button[aria-label*="Send message"]',
        'button[aria-label*="Send"]',
        'button[data-test-id="send-button"]',
        "button.send-button",
        'button[aria-label*="Submit"]',
    ),
    model_picker_button=(
        'button[data-test-id="bard-mode-menu-button"]',
        'button[aria-label*="model"]',
        "bard-mode-switcher button",
        'button[aria-label*="mode"]',
        'button[data-test-id*="model"]',
    ),
    model_option=(
        '[role="menuitemradio"]',
        '[role="menuitem"]',
        "mat-option",
        '[role="option"]',
        'button[role="menuitemradio"]',
    ),
    response_container=(
        "model-response message-content",
        "message-content.model-response-text",
        'div[data-test-id="model-response"]',
    ),
    stop_button=(
        'button[aria-label*="Stop response"]',
        'button[aria-label*="Stop generating"]',
        'button[data-test-id="stop-button"]',
        'button[aria-label*="Stop"]',
    ),
    sign_in_indicator=(
        'a[aria-label*="Sign in"]',
        'a[href*="accounts.google.com/ServiceLogin"]',
        'button:has-text("Sign in")',
    ),
    verification_indicator=(
        'iframe[src*="recaptcha"]',
        'iframe[title*="reCAPTCHA"]',
        "text=Verify it's you",
        "text=unusual traffic",
    ),
    tool_activity_indicator=(
        '[data-test-id="tool-call-loading"]',
        '[aria-busy="true"]',
        "mcp-tool-call-status",
        "text=Calling tool",
    ),
    approval_card=(
        "remy-confirmation-card-v2",
        "gem-banner.remy-confirmation-card-v2",
        '[data-test-id="mcp-approval-card"]',
        '[role="dialog"]:has-text("Allow")',
        ".mcp-confirmation-card",
    ),
    task_mode_button=(
        'chat-spark-toggle button:has-text("Task")',
        'chat-spark-toggle gem-segmented-button[data-value="40"] button',
        'button[data-test-id*="task-mode"]',
        'button[role="tab"]:text-is("Task")',
        '[role="radio"]:text-is("Task")',
        'button[aria-label="Task"]',
        'button[aria-label="Task mode"]',
    ),
    chat_mode_button=(
        'chat-spark-toggle button:has-text("Chat")',
        'chat-spark-toggle gem-segmented-button[data-value="0"] button',
        'button[data-test-id*="chat-mode"]',
        'button[role="tab"]:text-is("Chat")',
        '[role="radio"]:text-is("Chat")',
        'button[aria-label="Chat"]',
        'button[aria-label="Chat mode"]',
    ),
    thinking_level_trigger=(
        '[role="menuitem"]:has-text("Thinking level")',
        'button:has-text("Thinking level")',
    ),
    thinking_level_option=(
        '[role="menuitemradio"]',
        '[role="menuitem"]',
        "mat-option",
        '[role="option"]',
    ),
    action_list_container=(
        "model-thoughts",
        "thoughts-container",
        '[data-test-id="thinking-container"]',
        '[data-test-id="thought-process"]',
        '[data-test-id="action-list"]',
        "tool-call-list",
        ".thoughts-container",
    ),
    action_item=(
        '[data-test-id="action-item"]',
        '[data-test-id="thinking-step"]',
        '[data-test-id="tool-call-item"]',
        "tool-call-item",
        "thought-step",
        "mcp-tool-call-status",
        '[data-test-id="tool-call-loading"]',
        ".thought-step",
        ".action-step",
        ".tool-call-step",
    ),
)


def build_selectors(overrides: SelectorsConfig | None = None) -> SelectorSet:
    if overrides is None:
        return _DEFAULTS
    return SelectorSet(
        composer=(*overrides.composer, *_DEFAULTS.composer),
        send_button=(*overrides.send_button, *_DEFAULTS.send_button),
        model_picker_button=(*overrides.model_picker_button, *_DEFAULTS.model_picker_button),
        model_option=(*overrides.model_option, *_DEFAULTS.model_option),
        response_container=(*overrides.response_container, *_DEFAULTS.response_container),
        stop_button=(*overrides.stop_button, *_DEFAULTS.stop_button),
        sign_in_indicator=(*overrides.sign_in_indicator, *_DEFAULTS.sign_in_indicator),
        verification_indicator=(*overrides.verification_indicator, *_DEFAULTS.verification_indicator),
        tool_activity_indicator=(*overrides.tool_activity_indicator, *_DEFAULTS.tool_activity_indicator),
        approval_card=(*overrides.approval_card, *_DEFAULTS.approval_card),
        task_mode_button=(*overrides.task_mode_button, *_DEFAULTS.task_mode_button),
        chat_mode_button=(*overrides.chat_mode_button, *_DEFAULTS.chat_mode_button),
        thinking_level_trigger=(*overrides.thinking_level_trigger, *_DEFAULTS.thinking_level_trigger),
        thinking_level_option=(*overrides.thinking_level_option, *_DEFAULTS.thinking_level_option),
        action_list_container=(*overrides.action_list_container, *_DEFAULTS.action_list_container),
        action_item=(*overrides.action_item, *_DEFAULTS.action_item),
    )
