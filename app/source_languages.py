"""Program languages the product can change but has no checks for.

Without them, a finished change would count as no implementation at all.
"""

OTHER_PROGRAM_EXTENSIONS = frozenset(
    ".mjs .cjs .vue .svelte .go .rs .java .kt .kts .swift .scala .dart .c .h .cc "
    ".cpp .hpp .cs .rb .php .lua .sql".split()
)
