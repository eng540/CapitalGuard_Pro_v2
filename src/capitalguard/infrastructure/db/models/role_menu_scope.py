"""Scopes this bot may have written for the additional role-menu test cohort."""
from sqlalchemy import BigInteger, Column, String

from .base import Base


class RoleMenuScope(Base):
    __tablename__ = 'role_menu_test_scopes'

    bot_id = Column(BigInteger, primary_key=True)
    chat_id = Column(BigInteger, primary_key=True)
    language = Column(String(2), primary_key=True)  # empty = unqualified chat scope
