import { useRef, type KeyboardEvent } from "react";

import { requestEnterAction } from "./request-enter";

export function useRequestEnter(canSubmit: boolean) {
  const composing = useRef(false);
  const endedAt = useRef(-Infinity);

  return {
    onCompositionStart() { composing.current = true; },
    onCompositionEnd() {
      composing.current = false;
      endedAt.current = performance.now();
    },
    onBlur() {
      if (composing.current) {
        composing.current = false;
        endedAt.current = performance.now();
      }
    },
    onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
      const action = requestEnterAction({
        key: event.key,
        shiftKey: event.shiftKey,
        keyCode: event.keyCode || event.nativeEvent.keyCode,
        nativeIsComposing: event.nativeEvent.isComposing,
        composing: composing.current,
        elapsedSinceComposition: performance.now() - endedAt.current,
        repeat: event.repeat,
      });
      if (action === "native") return;
      event.preventDefault();
      if (action === "submit" && canSubmit) event.currentTarget.form?.requestSubmit();
    },
  };
}
