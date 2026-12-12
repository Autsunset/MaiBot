from datetime import datetime, timedelta
from pathlib import Path

from sqlmodel import Session, create_engine
import pytest

from src.chat.message_receive.message import SessionMessage
from src.common import message_repository
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.common.database.database_model import Messages


def test_history_preserves_order_and_filters_across_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    Messages.__table__.create(engine)
    monkeypatch.setattr(message_repository, "get_db_session", lambda *, auto_commit: Session(engine))
    try:
        with Session(engine) as session:
            for index in range(530):
                timestamp = datetime(2026, 1, 1) + timedelta(seconds=index // 2)
                message = SessionMessage(str(index), timestamp, "test")
                message.session_id = "chat"
                message.message_info = MessageInfo(UserInfo("user", "测试"))
                if index % 3 == 0:
                    message.message_info.additional_config["intercept_message_level"] = 2
                message.raw_message = MessageSequence([TextComponent(str(index))])
                session.add(message.to_db_instance())
            session.commit()

        latest = message_repository.find_messages(session_id="chat", limit=301, filter_intercept_message_level=1)
        assert [item.message_id for item in latest] == [str(index) for index in range(229, 530) if index % 3]
        earliest = message_repository.find_messages(session_id="chat", limit=301, limit_mode="earliest")
        assert [item.message_id for item in earliest] == [str(index) for index in range(301)]
        history = message_repository.find_messages(session_id="chat", sort=[("id", -1)])
        assert [item.message_id for item in history] == [str(index) for index in reversed(range(530))]
    finally:
        engine.dispose()
