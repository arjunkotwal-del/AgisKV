"""Backwards-compatible alias exporting the 100% pure-Python AegisKV engine."""

from gateway.core_engine import PythonCoreEngine

CppCoreBridge = PythonCoreEngine

__all__ = ["CppCoreBridge", "PythonCoreEngine"]
