import { Card } from "@/components/ui/card";

/** Once the PI stops questionnaire data collection (backend apps/sampling/closure.py, PI 6 Dec 2026). */
export interface QuanClosed {
  closed_at: string;
  message: string;
}

export function QuanClosedNotice({ closed }: { closed?: QuanClosed | null }) {
  if (!closed) return null;
  return (
    <Card className="mb-4 space-y-1 border-warning">
      <p className="font-medium">Questionnaires: data collection closed</p>
      <p className="text-sm">
        {closed.message} Your questionnaire cases have been taken off your list, and no new questionnaire can be
        filled in. Thank you for your work on the study.
      </p>
    </Card>
  );
}
