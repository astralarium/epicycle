"""Requires the epicycle package at ecy's own version, the release tag's."""

from setuptools import setup
from setuptools_scm import get_version

version = get_version(root="../..", relative_to=__file__)
setup(install_requires=[f"epicycle=={version}"])
