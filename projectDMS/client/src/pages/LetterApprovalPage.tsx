import { useStepUp } from "@/hooks/useStepUp";
import { LETTER_FINAL_APPROVAL_ACTION, isStepUpCancelled, runWithStepUp } from "@/services/step-up";
import { requestErrorText } from "@/services/active-scope";
import React, { useCallback, useMemo } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { BenchReviewLink } from '@/components/letter-bench/BenchRoutes';
import { ArrowLeft } from 'lucide-react';
import { useLetterWorkflow } from '@/hooks/useLetterWorkflow';
import LetterApprovalComponent from '@/components/letter-workflow/LetterApprovalComponent';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { useToast } from '@/hooks/use-toast';
import {
  mapLetterToUi,
  UILetter,
} from '@/utils/letterWorkflowMapping';

const LetterApprovalPage = () => {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const {
    letters,
    users,
    completeLetter,
    sendBackLetter,
  } = useLetterWorkflow();
  const { toast } = useToast();
  const { requestToken, StepUpDialog } = useStepUp();

  const letter = useMemo(
    () => letters.find((entry) => entry.id === id),
    [letters, id]
  );
  const uiLetter: UILetter | null = useMemo(
    () => (letter ? mapLetterToUi(letter, users) : null),
    [letter, users]
  );

  // The letter's text is never saved here: the final approver signs it as it
  // stands and holds no edit right.
  const handleApproval = useCallback(
    async (updatedLetter: UILetter, note?: string) => {
      if (!id) return;
      const { status } = updatedLetter;
      try {
        if (status === 'Completed') {
          await runWithStepUp(
            requestToken,
            LETTER_FINAL_APPROVAL_ACTION,
            'Confirm final approval',
            (stepUpToken) => (stepUpToken ? completeLetter(id, { stepUpToken }) : completeLetter(id)),
            'Enter your password to give the final approval for this letter.'
          );
        }
        else await sendBackLetter(id, status === 'Rejected' ? { reject: true } : { comment: note });
      } catch (error: unknown) {
        // Closing the password prompt is a change of mind, not a failure.
        if (isStepUpCancelled(error)) return;
        const [title, fallback] =
          status === 'Completed'
            ? ['Completion failed', 'Unable to complete letter.']
            : status === 'Rejected'
              ? ['Letter not rejected', 'Unable to reject the letter.']
              : ['Letter not sent back', 'Unable to send the letter back.'];
        toast({ title, description: requestErrorText(error, fallback, 'letter'), variant: 'destructive' });
        return;
      }
      if (status === 'Completed') {
        toast({ title: 'Letter completed', description: 'Letter marked as completed.' });
        navigate(`/letters/${id}/completed`);
      } else if (status === 'Rejected') {
        toast({ title: 'Letter rejected', description: 'Letter marked as rejected.', variant: 'destructive' });
        navigate('/letters');
      } else {
        toast({ title: 'Sent back for review', description: 'Letter returned to reviewers.' });
        navigate(`/letters/${id}/review`);
      }
    },
    [id, completeLetter, sendBackLetter, navigate, toast, requestToken]
  );

  const handleCancel = () => {
    navigate('/letters');
  };

  if (!uiLetter) {
    return (
      <div className="container mx-auto p-6">
        <Card>
          <CardHeader>
            <CardTitle>Letter Not Found</CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-muted-foreground mb-4">
              The requested letter could not be found.
            </p>
            <Button onClick={() => navigate('/letters')}>
              <ArrowLeft className="mr-2 h-4 w-4" />
              Back to Letters
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="container mx-auto p-6 space-y-4">
      <h1 className="text-2xl font-bold">Letter Approval</h1>
      <BenchReviewLink letterId={id} />
      <div>
        <Button variant="ghost" onClick={() => navigate('/letters')}>
          <ArrowLeft className="mr-2 h-4 w-4" />
          Back to Letters
        </Button>
      </div>

  <Card>
        <CardHeader>
          <CardTitle>{uiLetter.title}</CardTitle>
        </CardHeader>
        <CardContent>
          <LetterApprovalComponent
            letter={uiLetter}
            onApproval={handleApproval}
            onCancel={handleCancel}
          />
        </CardContent>
      </Card>
      {StepUpDialog}
    </div>
  );
};

export default LetterApprovalPage;
