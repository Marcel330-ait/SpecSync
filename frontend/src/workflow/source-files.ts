import { XLSX_UPLOAD_MIB } from "../api";

export const sourceFileTypes = ".csv,.xlsx,.pdf,.png,.jpg,.jpeg";

export function sourceFileProblem(file: File): string | undefined {
  const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  if (!sourceFileTypes.split(",").includes(extension)) return "Choose a CSV, XLSX, PDF, PNG, or JPEG file.";
  if (!file.size) return "This file is empty.";
  const limit = extension === ".xlsx" ? XLSX_UPLOAD_MIB : extension === ".csv" ? 50 : 20;
  if (file.size > limit * 1024 * 1024) return `This file exceeds the ${limit} MiB limit.`;
  return undefined;
}
