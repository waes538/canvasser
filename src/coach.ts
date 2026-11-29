export type CoachingTask = {
  id: string;
  title: string;
  detail: string;
  commands: string[];
  caution: string;
};

export type CoachingPlan = {
  title: string;
  tasks: CoachingTask[];
};

const SAMPLE_TITLE = "AWS lab";

export function buildCoachingPlan(markdown: string): CoachingPlan {
  const text = markdown.replace(/\r\n/g, "\n").trim();
  if (!text) {
    throw new Error("Paste lab instructions before building a plan.");
  }

  const title = firstHeading(text) ?? SAMPLE_TITLE;
  const sections = splitSections(text);
  if (sections.length === 0) {
    throw new Error("No tasks found. Use headings or a numbered list.");
  }

  return {
    title,
    tasks: sections.map((section, index) => {
      const commands = extractCommands(section.body);
      const detail = stripCode(section.body);
      return {
        id: `task_${index + 1}`,
        title: section.title,
        detail: detail || "Follow the lab guide for this step, then confirm the resource exists.",
        commands,
        caution: cautionFor(`${section.title}\n${section.body}`),
      };
    }),
  };
}

function firstHeading(text: string): string | null {
  const match = text.match(/^#{1,3}\s+(.+)$/m);
  return match?.[1]?.trim() || null;
}

function splitSections(text: string): {title: string; body: string}[] {
  const headingParts = text.split(/^(#{2,3}\s+.+)$/m).filter((part) => part.trim());
  const sections: {title: string; body: string}[] = [];
  for (let i = 0; i < headingParts.length; i += 1) {
    const part = headingParts[i];
    if (/^#{2,3}\s+/.test(part)) {
      const title = part.replace(/^#{2,3}\s+/, "").trim();
      const body = headingParts[i + 1] && !/^#{2,3}\s+/.test(headingParts[i + 1]) ? headingParts[i + 1] : "";
      if (!/^#{2,3}\s+/.test(headingParts[i + 1] ?? "#")) {
        i += 1;
      }
      sections.push({title, body: body.trim()});
    }
  }
  if (sections.length > 0) {
    return sections;
  }

  const numbered = text.split(/^(?=\d+[.)]\s+)/m).map((part) => part.trim()).filter(Boolean);
  for (const part of numbered) {
    const match = part.match(/^(\d+)[.)]\s+([^\n]+)([\s\S]*)$/);
    if (!match) {
      continue;
    }
    sections.push({title: match[2].trim(), body: match[3].trim()});
  }
  if (sections.length > 0) {
    return sections;
  }

  return [{title: titleFromParagraph(text), body: text}];
}

function titleFromParagraph(text: string): string {
  const line = text.split("\n").find((item) => item.trim() && !item.trim().startsWith("```"));
  return (line ?? SAMPLE_TITLE).replace(/^#+\s*/, "").trim().slice(0, 120);
}

function extractCommands(body: string): string[] {
  const commands: string[] = [];
  const fenced = body.matchAll(/```(?:bash|sh|shell)?\s*([\s\S]*?)```/gi);
  for (const match of fenced) {
    const block = match[1]
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith("#"));
    if (block.length > 0) {
      commands.push(block.join("\n"));
    }
  }
  return commands;
}

function stripCode(body: string): string {
  return body
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/[*_`]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function cautionFor(text: string): string {
  const lower = text.toLowerCase();
  if (/(secret|access key|session token|password|credential)/.test(lower)) {
    return "This step mentions credentials. Keep them in the lab session only, and do not commit them.";
  }
  if (/(delete|terminate|destroy|remove)/.test(lower)) {
    return "This step removes resources. Match the name in the lab guide before you run it.";
  }
  if (/(iam|policy|role)/.test(lower)) {
    return "This step changes access. Stay inside the lab account and the permissions the guide names.";
  }
  return "Run this in the lab account, then check that the resource matches the guide.";
}

export const SAMPLE_LAB = `# Monitor a static site

## Task 1: Create a log bucket
Create an S3 bucket for access logs in us-east-1. Block public access.

\`\`\`bash
aws s3api create-bucket --bucket lab-coach-logs --region us-east-1
aws s3api put-public-access-block --bucket lab-coach-logs --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
\`\`\`

## Task 2: Publish the site bucket
Create a second bucket for the site and turn on static website hosting.

\`\`\`bash
aws s3api create-bucket --bucket lab-coach-site --region us-east-1
aws s3 website s3://lab-coach-site/ --index-document index.html
\`\`\`

## Task 3: Alarm on 5xx responses
Add a CloudWatch alarm that watches HTTP 5xx responses from the site.

\`\`\`bash
aws cloudwatch put-metric-alarm --alarm-name lab-coach-5xx --metric-name 5xxError --namespace AWS/S3 --statistic Sum --period 300 --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold --evaluation-periods 1
\`\`\`
`;
