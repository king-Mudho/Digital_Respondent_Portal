import { Card } from "@/components/ui/card";

/** Once the KII target is reached the key informant interviews close (backend apps/kii/closure.py, PI 2 Dec 2026). */
export interface KiiClosed {
  closed_at: string;
  target: number;
  passed_at_close: number;
  message: string;
}

export function KiiClosedNotice({ closed }: { closed?: KiiClosed | null }) {
  if (!closed) return null;
  return (
    <Card className="mb-4 space-y-1 border-success">
      <p className="font-medium text-success">Key informant interviews: target reached</p>
      <p className="text-sm">
        {closed.message} Your KII informants have been taken off your list. Please put all your calls into the Main-400
        questionnaires.
      </p>
    </Card>
  );
}
