import { useEffect, useId, useRef, useState, type ReactNode } from "react";

type ControlAttributes = {
  id: string;
  name: string;
  "aria-invalid": true | undefined;
  "aria-describedby": string | undefined;
};

export function Field({ id, name, label, hint, error, children }: {
  id: string;
  name: string;
  label: string;
  hint?: string;
  error?: string;
  children: (attributes: ControlAttributes) => ReactNode;
}) {
  const descriptions = [hint && `${id}-hint`, error && `${id}-error`].filter(Boolean);

  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {hint && <p id={`${id}-hint`} className="hint">{hint}</p>}
      {children({ id, name, "aria-invalid": error ? true : undefined,
        "aria-describedby": descriptions.join(" ") || undefined })}
      {error && <p id={`${id}-error`} className="field-error">{error}</p>}
    </div>
  );
}

export type FieldErrors<K extends string> = Partial<Record<K, string>>;
export type FormFailure<K extends string> = { message?: string; fields?: FieldErrors<K> };

export function ErrorSummary<K extends string>({ failure, labels, idFor }: {
  failure: FormFailure<K>;
  labels: Record<K, string>;
  idFor: (name: K) => string;
}) {
  const headingId = useId();
  const summary = useRef<HTMLDivElement>(null);
  const fields = (Object.keys(labels) as K[]).filter((name) => failure.fields?.[name]);

  useEffect(() => { summary.current?.focus(); }, [failure]);

  return (
    <div ref={summary} className="error-summary" tabIndex={-1} role="group" aria-labelledby={headingId}>
      <h2 id={headingId}>{fields.length ? "Check the highlighted fields" : "Couldn’t save your changes"}</h2>
      {failure.message && <p>{failure.message}</p>}
      {fields.length > 0 && (
        <ul>
          {fields.map((name) => (
            <li key={name}>
              <a href={`#${idFor(name)}`} onClick={(event) => {
                event.preventDefault();
                event.currentTarget.ownerDocument.getElementById(idFor(name))?.focus();
              }}>{labels[name]}: {failure.fields?.[name]}</a>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function useFormFeedback<K extends string>() {
  const prefix = useId();
  const submitting = useRef(false);
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<FormFailure<K>>();
  const [succeeded, setSucceeded] = useState(false);

  async function submit(save: () => Promise<FormFailure<K> | void>) {
    if (submitting.current) return;
    submitting.current = true;
    setPending(true);
    setFailure(undefined);
    setSucceeded(false);
    try {
      const result = await save();
      if (result) setFailure({ ...result });
      else setSucceeded(true);
    } catch {
      setFailure({ message: "Your entries are still here. Check your connection and try again." });
    } finally {
      submitting.current = false;
      setPending(false);
    }
  }

  function showValidation(fields: FieldErrors<K>) {
    setSucceeded(false);
    setFailure({ fields });
  }

  return {
    idFor: (name: K) => `${prefix}-${name}`, failure, pending, succeeded, submit, showValidation,
    clear: () => setFailure(undefined),
    markEdited: () => setSucceeded(false),
  };
}
