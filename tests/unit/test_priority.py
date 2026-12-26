"""
测试任务优先级功能。

验证紧急任务优先处理、普通任务正常排队、重试任务最低优先级。
"""

import pytest
from src.db.models import TaskPriority, RETRY_QUEUE_PRIORITY, calculate_queue_priority


def test_priority_enum_values():
    """测试优先级枚举值定义正确。"""
    assert TaskPriority.URGENT.value == "urgent"
    assert TaskPriority.NORMAL.value == "normal"


def test_calculate_queue_priority():
    """测试优先级计算函数。"""
    # urgent 任务全局最高优先级（0）
    assert calculate_queue_priority(TaskPriority.URGENT, True, True) == 0
    assert calculate_queue_priority(TaskPriority.URGENT, True, False) == 0
    assert calculate_queue_priority(TaskPriority.URGENT, False, True) == 0

    # normal 任务根据类型分级
    # 仅字幕任务：高优先级（1）
    assert calculate_queue_priority(TaskPriority.NORMAL, False, True) == 1
    # 音频/混合任务：中等优先级（2）
    assert calculate_queue_priority(TaskPriority.NORMAL, True, True) == 2
    assert calculate_queue_priority(TaskPriority.NORMAL, True, False) == 2


def test_retry_queue_priority():
    """测试重试任务优先级是最低。"""
    assert RETRY_QUEUE_PRIORITY == 3


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
