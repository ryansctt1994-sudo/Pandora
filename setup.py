"""
Setup configuration for Pandora AIOS
"""

from setuptools import setup, find_packages

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

setup(
    name="pandora-aios",
    version="0.1.0",
    author="Pandora AIOS Team",
    description="An AI Computer Operating System",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/ryansctt1994-sudo/Pandora",
    packages=find_packages(exclude=("tests", "tests.*")),
    # main.py backs the console script; the agent is a top-level module too.
    py_modules=["main", "self_learning_agent"],
    extras_require={
        # ethics/authorization.py signs reviewer statements with Ed25519.
        "authorization": ["cryptography>=42.0.0"],
    },
    classifiers=[
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Topic :: Software Development :: Libraries :: Python Modules",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
    ],
    # CI tests 3.11-3.13; the native module's stable ABI floor is 3.10.
    python_requires=">=3.10",
    entry_points={
        "console_scripts": [
            "pandora=main:main",
        ],
    },
)
