"""Noninteractive ASGI entry point for automated checks."""
from .web import create_app

app = create_app()
