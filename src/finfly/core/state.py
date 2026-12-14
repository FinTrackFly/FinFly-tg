from aiogram.fsm.state import State, StatesGroup


class CardForm(StatesGroup):
    """Добавление карты пользователя."""

    name = State()
    last4 = State()
    rule = State()
    delete = State()


class OperationForm(StatesGroup):
    value = State()
    manual_line = State()
    preview = State()
    choice = State()
    history_search = State()


OPERATION_FORM_PENDING = "operation_form_pending"
MANUAL_DRAFT = "manual_draft"
