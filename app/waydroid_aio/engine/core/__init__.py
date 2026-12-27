"""
核心模块
"""

from .constants import (
    APP_ID,
    APP_TITLE,
    DEFAULT_WIDGET_HEIGHT,
    DEFAULT_WIDGET_WIDTH,
    MIN_WIDGET_HEIGHT,
    MIN_WIDGET_WIDTH,
    RESIZE_BORDER_WIDTH,
    RESIZE_STRATEGIES,
    WIDGET_TYPES,
)
from .control_msg import (
    ControlMsg,
    ControlMsgType,
    InjectKeycodeMsg,
    InjectScrollEventMsg,
    InjectTextMsg,
    InjectTouchEventMsg,
    PointerId,
    scale_coordinates,
    to_fixed_point_i16,
    to_fixed_point_u16,
)
from .event_bus import Event, EventBus, EventType
from .handler.event_handlers import (
    InputEventHandler,
    InputEventHandlerChain,
    InputEventSource,
    InputEventType,
    InputModifierState,
)
from .key_system import (
    Key,
    KeyCombination,
    KeyRegistry,
    KeySymbolResolver,
    KeyType,
)
from .runtime import (
    ControllerRuntimeContext,
    DefaultHandlerRuntimeConfig,
    PointerInputOwnership,
    ScreenGeometry,
)
from .server import Server
from .types import (
    Color,
    MenuCallback,
    MenuItemConfig,
    Position,
    ResizeDirection,
    ResizeStrategy,
    Size,
)
from .utils import (
    PointerIdManager,
    PointerIdManagerStatus,
    clamp,
    generate_random_position,
    is_point_in_rect,
)

__all__ = [
    # 常量
    "APP_ID",
    "APP_TITLE",
    "DEFAULT_WIDGET_HEIGHT",
    "DEFAULT_WIDGET_WIDTH",
    "MIN_WIDGET_HEIGHT",
    "MIN_WIDGET_WIDTH",
    "RESIZE_BORDER_WIDTH",
    "RESIZE_STRATEGIES",
    "WIDGET_TYPES",
    # 控制消息
    "ControlMsg",
    "ControlMsgType",
    "InjectKeycodeMsg",
    "InjectScrollEventMsg",
    "InjectTextMsg",
    "InjectTouchEventMsg",
    "PointerId",
    "scale_coordinates",
    "to_fixed_point_i16",
    "to_fixed_point_u16",
    # 事件系统
    "EventBus",
    "Event",
    "EventType",
    # 输入事件处理
    "InputEventHandler",
    "InputEventHandlerChain",
    "InputEventSource",
    "InputEventType",
    "InputModifierState",
    # 按键系统
    "KeyCombination",
    "Key",
    "KeyType",
    "KeyRegistry",
    "KeySymbolResolver",
    "ControllerRuntimeContext",
    "DefaultHandlerRuntimeConfig",
    "PointerInputOwnership",
    "ScreenGeometry",
    # 服务器
    "Server",
    # 类型
    "Color",
    "MenuCallback",
    "MenuItemConfig",
    "Position",
    "ResizeDirection",
    "ResizeStrategy",
    "Size",
    # 工具
    "PointerIdManager",
    "PointerIdManagerStatus",
    "clamp",
    "generate_random_position",
    "is_point_in_rect",
]
