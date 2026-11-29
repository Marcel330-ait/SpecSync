interface RequestEnter {
  key: string;
  shiftKey: boolean;
  keyCode: number;
  nativeIsComposing: boolean;
  composing: boolean;
  elapsedSinceComposition: number;
  repeat: boolean;
}

export function requestEnterAction(event: RequestEnter): "native" | "block" | "submit" {
  if (event.key !== "Enter" || event.shiftKey) return "native";
  // The IME still needs to receive its selection-confirmation keystroke.
  if (event.nativeIsComposing || event.keyCode === 229 || event.composing) return "native";
  if (event.elapsedSinceComposition < 500 || event.repeat) return "block";
  return "submit";
}
