#!/usr/bin/env python3
"""
按键映射管理器
负责管理和处理所有的按键映射订阅和触发
"""

from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol, runtime_checkable

from waydroid_aio.core.log import logger
from waydroid_aio.engine.core.event_bus import Event, EventBus, EventType
from waydroid_aio.engine.core.handler.event_handlers import (
    InputEvent,
    InputEventSource,
    InputEventType,
)
from waydroid_aio.engine.core.key_system import Key, KeyCombination

MappingTriggerCallback = Callable[[KeyCombination, InputEvent], bool]
MappingReleaseCallback = Callable[[KeyCombination, InputEvent | None], bool]

# Shared registry of Emulator Window shortcuts that cannot be captured by mapping controls.
RESERVED_SHORTCUTS: dict[str, str] = {
    "F1": "Key Mapping",
    "Shift+F1": "Toggle Input Profile Edit Mode",
    "F2": "Toggle Keymap Hint Overlay",
    "F3": "Toggle Performance HUD",
    "F9": "Take Screenshot",
    "Shift+F9": "Toggle Screen Recording",
    "F11": "Toggle Fullscreen",
    "F12": "Toggle Control Hints",
    "Alt+F4": "Close Window",
    "Alt+G": "Toggle Mini Mode",
    "Ctrl+Q": "Quit Application",
    "Ctrl+0": "Volume Controls",
    "Ctrl+R": "Rotate Display",
    "Ctrl+Shift+S": "Pause / Resume Sync Group",
    "Ctrl+Alt+H": "Boss Key (Hide / Restore Windows)",
    "Ctrl+Tab": "Switch App Tab",
    "Ctrl+Shift+Tab": "Previous App Tab",
    "Ctrl+[": "Previous Input Profile",
    "Ctrl+]": "Next Input Profile",
    "Ctrl+?": "Keyboard Shortcuts",
}

_MODIFIER_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctrl": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "super": "super",
    "meta": "meta",
}


def _normalize_shortcut_tokens(tokens: list[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for raw in tokens:
        tok = raw.strip()
        if not tok:
            continue
        if len(tok) > 2 and tok[-2:] in ("_L", "_R", "_l", "_r"):
            tok = tok[:-2]
        lowered = tok.casefold()
        normalized.add(_MODIFIER_ALIASES.get(lowered, lowered))
    return frozenset(normalized)


_NORMALIZED_RESERVED_SHORTCUTS: dict[frozenset[str], str] = {
    _normalize_shortcut_tokens(key.split("+")): reason for key, reason in RESERVED_SHORTCUTS.items()
}


def is_reserved_shortcut(combo: KeyCombination | str) -> str | None:
    """Return the human-readable reason if `combo` collides with a reserved Emulator Window shortcut."""
    label = str(combo).strip()
    if label in RESERVED_SHORTCUTS:
        return RESERVED_SHORTCUTS[label]
    if isinstance(combo, KeyCombination):
        tokens = [k.name for k in combo.keys]
        norm = _normalize_shortcut_tokens(tokens)
        if norm in _NORMALIZED_RESERVED_SHORTCUTS:
            return _NORMALIZED_RESERVED_SHORTCUTS[norm]
        names = "+".join(tokens)
        if names in RESERVED_SHORTCUTS:
            return RESERVED_SHORTCUTS[names]
    if label:
        norm_label = _normalize_shortcut_tokens(label.split("+"))
        if norm_label in _NORMALIZED_RESERVED_SHORTCUTS:
            return _NORMALIZED_RESERVED_SHORTCUTS[norm_label]
    return None


@runtime_checkable
class KeyMappingTarget(Protocol):
    """Object that can receive key mapping callbacks."""

    def on_key_triggered(
        self,
        key_combination: KeyCombination | None = None,
        event: InputEvent | None = None,
    ) -> bool: ...

    def on_key_released(
        self,
        key_combination: KeyCombination | None = None,
        event: InputEvent | None = None,
    ) -> bool: ...


@dataclass(slots=True)
class KeySubscription:
    """按键订阅信息"""

    target_id: int
    target_name: str
    key_combination: KeyCombination
    trigger_callback: MappingTriggerCallback
    release_callback: MappingReleaseCallback
    condition: Callable[[], bool] | None = None
    required_states: list[str] | None = None
    reentrant: bool = False  # 是否支持重入（长按重复触发）


class KeyMappingManager:
    """按键映射管理器 - 单例"""

    def __init__(self, event_bus: EventBus):
        # 防止重复初始化
        self._key_subscriptions: dict[KeyCombination, list[KeySubscription]] = {}
        self._sorted_combos: tuple[tuple[KeyCombination, frozenset[Key]], ...] = ()
        self._combos_dirty: bool = True
        self._pressed_keys: set[Key] = set()
        self._triggered_mappings: dict[KeyCombination, set[Key]] = {}

        # 为了检查依赖状态，需要一个对widget状态的引用，暂时留空
        self._widget_states: dict[int, dict[str, Any]] = {}
        self.event_bus = event_bus

        self.event_bus.subscribe(EventType.MACRO_KEY_PRESSED, self._on_macro_key_pressed)
        self.event_bus.subscribe(EventType.MACRO_KEY_RELEASED, self._on_macro_key_released)

    def _on_macro_key_pressed(self, event: Event[Key]):
        self.handle_key_press(
            InputEvent(
                event_type=InputEventType.KEY_PRESS,
                key=event.data,
                source=InputEventSource.MACRO,
            )
        )

    def _on_macro_key_released(self, event: Event[Key]):
        self.handle_key_release(
            InputEvent(
                event_type=InputEventType.KEY_RELEASE,
                key=event.data,
                source=InputEventSource.MACRO,
            )
        )

    def subscribe(
        self,
        target: KeyMappingTarget,
        key_combination: KeyCombination,
        condition: Callable[[], bool] | None = None,
        required_states: list[str] | None = None,
        reentrant: bool | None = None,
    ) -> bool:
        """订阅按键事件"""
        if not key_combination or getattr(target, "REQUIRES_ANALOG_TRIGGER", False) is True:
            # Analog-only controls use the same editable keycaps and saved bindings
            # as buttons, but never participate in digital chord arbitration.
            return False

        trigger_callback = getattr(target, "on_key_triggered", None)
        release_callback = getattr(target, "on_key_released", None)
        if not callable(trigger_callback) or not callable(release_callback):
            logger.warning(
                f"Skip key mapping subscription for {type(target).__name__}: "
                "target does not implement key mapping callbacks"
            )
            return False

        target_id = id(target)
        target_name = type(target).__name__

        subscription = KeySubscription(
            target_id=target_id,
            target_name=target_name,
            key_combination=key_combination,
            trigger_callback=trigger_callback,
            release_callback=release_callback,
            condition=condition,
            required_states=required_states or [],
            reentrant=(self.get_target_reentrant(target) if reentrant is None else reentrant),
        )

        if key_combination not in self._key_subscriptions:
            self._key_subscriptions[key_combination] = []
        self._key_subscriptions[key_combination].append(subscription)
        self._combos_dirty = True

        return True

    def unsubscribe(self, widget: KeyMappingTarget) -> bool:
        """取消widget的所有按键订阅"""
        target_id = id(widget)
        # 创建一个副本进行迭代，因为我们可能会在循环中修改字典
        for key_combination in list(self._key_subscriptions.keys()):
            # 过滤掉属于该widget的订阅
            self._key_subscriptions[key_combination] = [
                sub
                for sub in self._key_subscriptions[key_combination]
                if sub.target_id != target_id
            ]

            # 如果某个key_combination的订阅列表空了，就从字典中移除它
            if not self._key_subscriptions[key_combination]:
                del self._key_subscriptions[key_combination]
                self._combos_dirty = True

        return True

    def find_duplicates(self) -> dict[KeyCombination, list[KeySubscription]]:
        """Return every key combination currently bound to more than one distinct control."""
        duplicates: dict[KeyCombination, list[KeySubscription]] = {}
        for combo, subs in self._key_subscriptions.items():
            distinct_ids = {s.target_id for s in subs}
            if len(distinct_ids) > 1:
                duplicates[combo] = list(subs)
        return duplicates

    def duplicate_target_ids(self) -> set[int]:
        """Return target IDs participating in any duplicate key binding conflict."""
        ids: set[int] = set()
        for subs in self.find_duplicates().values():
            for sub in subs:
                ids.add(sub.target_id)
        return ids

    def resolve_duplicates(self) -> int:
        """Keep the first subscription per conflicting key combination and remove duplicates."""
        removed = 0
        for combo, subs in list(self._key_subscriptions.items()):
            seen: set[int] = set()
            kept: list[KeySubscription] = []
            for sub in subs:
                if not seen:
                    seen.add(sub.target_id)
                    kept.append(sub)
                elif sub.target_id in seen:
                    kept.append(sub)
                else:
                    removed += 1
            if len(kept) != len(subs):
                self._key_subscriptions[combo] = kept
                self._combos_dirty = True
        return removed

    def unsubscribe_key(self, widget: KeyMappingTarget, key_combination: KeyCombination) -> bool:
        """取消widget的特定按键订阅"""
        target_id = id(widget)

        if key_combination in self._key_subscriptions:
            self._key_subscriptions[key_combination] = [
                sub
                for sub in self._key_subscriptions[key_combination]
                if not (sub.target_id == target_id and sub.key_combination == key_combination)
            ]

            if not self._key_subscriptions[key_combination]:
                del self._key_subscriptions[key_combination]

        return True

    def get_subscriptions(self, widget: KeyMappingTarget) -> list[KeyCombination]:
        """获取widget的所有按键订阅"""
        target_id = id(widget)
        result: list[KeyCombination] = []

        for key_combination, subscriptions in self._key_subscriptions.items():
            if any(sub.target_id == target_id for sub in subscriptions):
                result.append(key_combination)

        return result

    def get_target_reentrant(self, target: KeyMappingTarget) -> bool:
        """Read reentrant capability from either class or instance metadata."""
        return bool(
            getattr(target, "IS_REENTRANT", False) or getattr(target, "is_reentrant", False)
        )

    def handle_key_press(self, event: InputEvent) -> bool:
        """处理按键按下事件，返回事件是否被消费"""
        if event.key:
            self._pressed_keys.add(event.key)

        triggered_new = self._check_and_trigger_mappings(event)

        # 如果触发了新映射，事件肯定被消费
        if triggered_new:
            return True

        # 检查是否有非重入的订阅正在处理这个按键
        # 只有当所有相关的订阅都是可重入的时，才允许事件传递给下一个handler
        for key_combination, triggered_keys in self._triggered_mappings.items():
            if event.key in triggered_keys:
                # 检查这个key_combination是否有非重入的订阅
                if key_combination in self._key_subscriptions:
                    has_non_reentrant = any(
                        not sub.reentrant for sub in self._key_subscriptions[key_combination]
                    )
                    if has_non_reentrant:
                        return True  # 有非重入的订阅在处理，消费事件

        return False

    def handle_key_release(self, event: InputEvent) -> bool:
        """处理按键释放事件，返回事件是否被消费"""
        if event.key not in self._pressed_keys:
            return False

        # 检查释放这个键是否会导致某个映射被释放
        released_a_mapping = self._check_mapping_release(event.key, event)

        # 从按下的键中移除
        self._pressed_keys.remove(event.key)

        # 在释放一个键后，可能会触发一个新的、更短的组合
        triggered_new_on_release = self._check_and_trigger_mappings(event)

        # 只要释放了旧的映射，或者触发了新的映射，都算事件被消费
        return released_a_mapping or triggered_new_on_release

    def _check_subscription_conditions(self, subscription: KeySubscription) -> bool:
        """检查订阅的触发条件"""
        if subscription.condition and not subscription.condition():
            return False

        if subscription.required_states:
            widget_states = self._widget_states.get(subscription.target_id, {})
            for state_name in subscription.required_states:
                if not widget_states.get(state_name):
                    return False

        return True

    def _get_sorted_combos(self) -> tuple[tuple[KeyCombination, frozenset[Key]], ...]:
        if self._combos_dirty:
            self._sorted_combos = tuple(
                sorted(
                    ((combo, frozenset(combo.keys)) for combo in self._key_subscriptions),
                    key=lambda item: len(item[1]),
                    reverse=True,
                )
            )
            self._combos_dirty = False
        return self._sorted_combos

    def _check_and_trigger_mappings(self, event: InputEvent) -> bool:
        """检查并触发匹配的映射"""
        if not self._pressed_keys or not self._key_subscriptions:
            return False
        triggered_any = False
        pressed = self._pressed_keys
        pressed_len = len(pressed)

        # Scan registered combinations longest-first ("Ctrl+Shift+A" before "Ctrl+A")
        for key_combination, combo_keys in self._get_sorted_combos():
            if len(combo_keys) > pressed_len or not combo_keys.issubset(pressed):
                continue
            subscriptions = self._key_subscriptions.get(key_combination)
            if not subscriptions:
                continue

            already_triggered = key_combination in self._triggered_mappings
            has_reentrant_subscription = any(sub.reentrant for sub in subscriptions)

            if already_triggered and not has_reentrant_subscription:
                continue

            if not already_triggered:
                self._triggered_mappings[key_combination] = set(combo_keys)

            combo_triggered_this_time = False
            try:
                for subscription in subscriptions:
                    if not self._check_subscription_conditions(subscription):
                        continue

                    if already_triggered and not subscription.reentrant:
                        continue

                    if subscription.trigger_callback(key_combination, event):
                        combo_triggered_this_time = True

                if combo_triggered_this_time:
                    triggered_any = True
                elif not already_triggered:
                    del self._triggered_mappings[key_combination]
            except Exception:
                if not already_triggered and key_combination in self._triggered_mappings:
                    del self._triggered_mappings[key_combination]
                raise

        return triggered_any

    def _check_mapping_release(self, released_key: Key, event: InputEvent | None = None) -> bool:
        """处理映射释放，返回是否有映射被释放"""
        released_any = False
        # 使用 list() 来创建副本，因为我们可能在循环中删除元素
        for mapping_key, related_keys in list(self._triggered_mappings.items()):
            if released_key in related_keys:
                if mapping_key in self._key_subscriptions:
                    for subscription in self._key_subscriptions[mapping_key]:
                        if subscription.release_callback(mapping_key, event):
                            released_any = True

                del self._triggered_mappings[mapping_key]
        return released_any

    def print_mappings(self):
        """Print current key mappings (for debugging)"""

        if not self._key_subscriptions:
            pass
        else:
            for key_combo, subscriptions in self._key_subscriptions.items():
                for sub in subscriptions:
                    conditions = []
                    if sub.condition:
                        conditions.append("custom condition")
                    if sub.required_states:
                        conditions.append(f"required states: {sub.required_states}")
                    if sub.reentrant:
                        conditions.append("reentrant")
                    conditions_str = f" ({', '.join(conditions)})" if conditions else ""
                    logger.debug(
                        f"Mapping: {key_combo} -> {sub.target_name}#{sub.target_id}{conditions_str}"
                    )

    def pulse_key(self, event):
        """Dispatch one wheel notch without retriggering unrelated held keys."""
        if event.key is None:
            return False
        pressed = self._pressed_keys | {event.key}
        matches = [
            combo
            for combo in self._key_subscriptions
            if event.key in combo and pressed.issuperset(combo.keys)
        ]
        # A modifier plus a notch takes precedence over the bare wheel. Keep
        # both contacts of a zoom together in a single press/release pulse.
        press = replace(event, event_type=InputEventType.KEY_PRESS)
        release = replace(event, event_type=InputEventType.KEY_RELEASE)
        handled = False
        for combo in sorted(matches, key=len, reverse=True):
            for sub in tuple(self._key_subscriptions[combo]):
                if self._check_subscription_conditions(sub) and sub.trigger_callback(combo, press):
                    sub.release_callback(combo, release)
                    handled = True
            if handled:
                break
        return handled

    def release_pressed(self):
        # A focus or task change may swallow the physical release. Release
        # each active mapping once, without triggering shorter combinations.
        for key in tuple(self._pressed_keys):
            self._check_mapping_release(key)
        self._pressed_keys.clear()

    def clear(self) -> None:
        """清空所有订阅和状态"""
        self._key_subscriptions.clear()
        self._pressed_keys.clear()
        self._triggered_mappings.clear()


# # 全局实例
# key_mapping_manager = KeyMappingManager()
