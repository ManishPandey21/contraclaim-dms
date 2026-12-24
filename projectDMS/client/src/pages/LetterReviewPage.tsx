import { requestErrorText } from "@/services/active-scope";
import React, { useCallback, useMemo } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { BenchReviewLink } from '@/components/letter-bench/BenchRoutes';
import { ArrowLeft } from 'lucide-react';
import { useLetterWorkflow } from '@/hooks/useLetterWorkflow';
import LetterReviewComponent from '@/components/letter-workflow/LetterReviewComponent';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { useToast } from '@/hooks/use-toast';
import {
  mapLetterToUi,
  UILetter,
} from '@/utils/letterWorkflowMapping';

const LetterReviewPage = () => {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const {
    letters,
    users,
    handleLetterUpdate,
    approveLetter,
    sendBackLetter,
  } = useLetterWorkflow();
  const { toast } = useToast();

  const letter = useMemo(
    () => letters.find((entry) => entry.id === id),
    [letters, id]
  );
  const uiLetter: UILetter | null = useMemo(
    () => (letter ? mapLetterToUi(letter, users) : null),
    [letter, users]
  );

  const handleReview = useCallback(
    async (updatedLetter: UILetter, note?: string) => {
      if (!id || !uiLetter) return;
      const approving = updatedLetter.status === 'Approval';
      try {
        // Save only a text the reviewer changed. Saving needs the drafter's edit
        // right, which a reviewer does not hold and does not need for either step.
        if (updatedLetter.content !== uiLetter.content) {
          await handleLetterUpdate(id, { content: updatedLetter.content });
        }
        if (approving) await approveLetter(id, note);
        else await sendBackLetter(id, { comment: note });
      } catch (error: unknown) {
        toast({
          title: approving ? 'Approval failed' : 'Letter not sent back',
          description: requestErrorText(
            error,
            approving ? 'Unable to move letter to approval.' : 'Unable to send the letter back.',
            'letter'
          ),
          variant: 'destructive',
        });
        return;
      }
      toast(
        approving
          ? { title: 'Letter approved', description: 'Letter progressed to the approval stage.' }
          : { title: 'Sent back to draft', description: 'Letter returned to drafter with your comments.' }
      );
      navigate(`/letters/${id}/${approving ? 'approval' : 'draft'}`);
    },
    [id, uiLetter, handleLetterUpdate, approveLetter, sendBackLetter, navigate, toast]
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
      <h1 className="text-2xl font-bold">Letter Review</h1>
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
          <LetterReviewComponent
            letter={uiLetter}
            onReview={handleReview}
            onCancel={handleCancel}
          />
        </CardContent>
      </Card>
    </div>
  );
};

export default LetterReviewPage;
