// Editor offsets and selections are measured against CodeMirror's LF document.
export const normalizeEditorText = (value: string) => value.replace(/\r\n?/g, "\n");
