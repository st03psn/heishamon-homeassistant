"""Control modules, one arbiter per actuator, and the rules for writing.

Pure logic without Home Assistant. Modules look at a snapshot of the heat
pump and the configured sensors and propose a value per actuator (or have no
opinion). The arbiter of each actuator picks one proposal by a fixed priority
order and the write policy says whether the value may be written now.

In this version nothing is written: Home Assistant runs the engine in shadow
mode and shows the decisions.
"""
