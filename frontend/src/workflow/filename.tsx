import { useLayoutEffect, useRef, useState } from "react";

import { shortenFileName } from "./shorten-filename";
import "./filename.css";

let canvas: CanvasRenderingContext2D | null = null;

export function FileName({ name }: { name: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  const [visibleName, setVisibleName] = useState(name);

  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    canvas ??= document.createElement("canvas").getContext("2d");
    const context = canvas;
    if (!context) return;
    let stopped = false;

    function update() {
      if (stopped || !element || !context) return;
      const style = getComputedStyle(element);
      context.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
      context.letterSpacing = style.letterSpacing === "normal" ? "0px" : style.letterSpacing;
      const next = shortenFileName(name, element.clientWidth, (value) => context.measureText(value).width);
      setVisibleName(next);
    }

    update();
    const resize = new ResizeObserver(update);
    resize.observe(element);
    document.fonts.addEventListener("loadingdone", update);
    return () => {
      stopped = true;
      resize.disconnect();
      document.fonts.removeEventListener("loadingdone", update);
    };
  }, [name]);

  const shortened = visibleName !== name;
  return (
    <span className="file-name" ref={ref} title={name}>
      <bdi className="file-name-text" aria-hidden={shortened || undefined}>{visibleName}</bdi>
      {shortened ? <span className="sr-only">{name}</span> : null}
    </span>
  );
}
