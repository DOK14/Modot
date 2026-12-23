# Chat notes example

[简体中文](README.md)

In Modot, open **Extensions → Plugins** and install this directory. Then choose `session-memory-notes` under **Memory provider**. Installing the package leaves it disabled until you select it.

This example uses a data-only memory adapter. It keeps a flat list of notes across turns in the same chat. You can read and update notes or restore earlier versions. The default memory tree provides promotion to project memory, habits and weights. [Memory settings and providers](../../docs/modules.en.md#memory-settings-and-providers) · [Provider capabilities and limits](../../docs/memory-providers.md)

Switching providers or uninstalling the package keeps its data in place. The data stays separate from the default tree, and Modot leaves reinstallation up to you. You can switch between the default tree and chat notes at any time. Choose **No memory** to continue ordinary tasks with memory turned off.

The manifest selects a built-in data adapter. Modot runs it without executing code from the package, extending permissions to other directories or starting a separate model loop.
